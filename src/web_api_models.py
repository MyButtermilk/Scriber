"""Transcript models, error types, and audio/voice admission helpers for src.web_api."""

from __future__ import annotations

import asyncio
import sqlite3
import sys
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from src.api.voice_component_routes import (
    VoiceEnrollmentAdmission,
    VoiceEnrollmentLossHandler,
    VoiceEnrollmentUnavailable,
)
from src.core.media_progress import MediaProgress
from src.core.provider_errors import ProviderTransportError
from src.core.ws_contracts import state_event
from src.data.audio_admission_store import AudioAdmissionClaim, AudioAdmissionConflict, AudioAdmissionStore
from src.data.transcript_index import extend_preview
from src.runtime.audio_admission import AudioAdmissionLossHandler, AudioAdmissionOwner
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.web_api_meeting_helpers import _MeetingCaptureOwnership

if TYPE_CHECKING:
    from src.data.job_store import JobRecord
    from src.web_api import SummaryStatus, TranscriptStatus, TranscriptType


def _wa() -> Any:
    return sys.modules["src.web_api"]


@dataclass
class TranscriptRecord:
    id: str
    title: str
    date: str
    duration: str
    status: TranscriptStatus
    type: TranscriptType
    language: str
    step: str = ""
    source_url: str = ""
    channel: str = ""
    thumbnail_url: str = ""
    content: str = ""
    created_at: str = field(default_factory=lambda: _wa().datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: _wa().datetime.now().isoformat())
    processing_started_at: str = ""
    summary: str = ""
    summary_format: str = "markdown"
    summary_status: SummaryStatus = "idle"
    summary_error: str = ""
    summary_updated_at: str = ""
    media_error: str = ""

    _started_at_monotonic: float | None = None
    _last_segment: str = ""
    _preview: str = ""
    _preview_words: list[str] = field(default_factory=list)
    _preview_has_more: bool = False
    _pending_content_segments: list[str] = field(default_factory=list, repr=False)
    _content_loaded: bool = True
    _summary_loaded: bool = True
    _youtube_prefer_captions: bool | None = None
    _youtube_stt_provider_used: str = ""
    _persistence_failed: bool = False
    _queued_retry: tuple[str, int] | None = field(default=None, repr=False, compare=False)
    _job_claim_lost: bool = field(default=False, init=False, repr=False, compare=False)
    _job_claim: tuple[str, int] | None = field(default=None, init=False, repr=False, compare=False)
    _queued_stop: JobRecord | None = field(default=None, init=False, repr=False, compare=False)
    # Kept outside to_public(), which is also used for durable parent writes.
    _media_progress: MediaProgress = field(default_factory=MediaProgress, repr=False, compare=False)
    # Submission acknowledgement only. A later history read uses the reconciled job.
    admission_pending: bool = field(default=False, init=False, repr=False, compare=False)
    live_final_sequence: int = field(default=0, init=False, repr=False, compare=False)

    @property
    def media_progress_active(self) -> bool:
        return (
            self.type in ("file", "youtube")
            and self.status == "processing"
            and self.step not in ("Stopping...", "Cancellation pending", "Deleting")
        )

    def content_text(self) -> str:
        if self._pending_content_segments:
            parts = self._pending_content_segments
            self.content = "\n\n".join([self.content, *parts] if self.content else parts)
            self._pending_content_segments.clear()
        return self.content

    def to_submission(self) -> dict[str, Any]:
        """File and YouTube acknowledgements can precede durable job reconciliation."""
        result = self.to_public(include_content=True)
        if self.admission_pending:
            result["admissionPending"] = True
        return result

    def to_public(self, *, include_content: bool) -> dict[str, Any]:
        # Dynamically calculate date label based on created_at to ensure
        # "Today" and "Yesterday" are always accurate relative to current time
        display_date = self.date
        if self.created_at:
            try:
                created_ts = _wa().datetime.fromisoformat(self.created_at.replace("Z", "+00:00"))
                display_date = _wa()._format_date_label(created_ts)
            except ValueError, TypeError:
                pass  # Fall back to stored date if parsing fails

        step_value = self.step
        # If summary already exists, avoid showing a stale "Summarizing..." badge.
        if (self.summary or self.summary_status == "completed") and "summariz" in (self.step or "").lower():
            step_value = "Completed"

        data: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "date": display_date,
            "duration": self.duration,
            "status": self.status,
            "type": self.type,
            "language": self.language,
            "step": step_value,
            # File upload paths are private runtime ownership metadata. The
            # durable job payload keeps the path needed for resume/cleanup;
            # REST, SQLite transcript history, logs, and exports must not expose
            # an absolute local filesystem path.
            "sourceUrl": "" if self.type == "file" else self.source_url,
            "channel": self.channel,
            "thumbnailUrl": self.thumbnail_url,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "processingStartedAt": self.processing_started_at,
            "summaryStatus": self.summary_status,
            "summaryError": self.summary_error,
            "summaryUpdatedAt": self.summary_updated_at,
            "summaryFormat": self.summary_format,
            "mediaError": self.media_error if self.status == "failed" else "",
        }

        content = self.content_text() if include_content or not self._preview else self.content
        if not self._preview and content:
            self._extend_preview(content)
        data["preview"] = self._preview or self.title

        if include_content:
            data["content"] = content
            data["summary"] = self.summary
        return data

    def mark_summary_pending(self) -> None:
        now = _wa().datetime.now().isoformat()
        self.summary_status = "pending"
        self.summary_error = ""
        self.summary_updated_at = now
        self.step = "Summarizing..."
        self.updated_at = now

    def mark_summary_completed(self, summary: str, summary_format: str = "html") -> None:
        now = _wa().datetime.now().isoformat()
        self.summary = summary
        normalized_format = (summary_format or "").strip().lower()
        self.summary_format = normalized_format if normalized_format in {"html", "markdown"} else "markdown"
        self.summary_status = "completed"
        self.summary_error = ""
        self.summary_updated_at = now
        self.step = "Completed"
        self.updated_at = now

    def mark_summary_failed(self, error: Exception | str) -> None:
        now = _wa().datetime.now().isoformat()
        self.summary_status = "failed"
        self.summary_error = str(error) or "Summary generation failed"
        self.summary_updated_at = now
        self.step = "Completed"
        self.updated_at = now

    def start(self) -> None:
        self._started_at_monotonic = _wa().time.monotonic()
        self.processing_started_at = _wa().datetime.now().isoformat()

    def finish(self, status: TranscriptStatus) -> None:
        self.content_text()
        self.status = status
        elapsed = 0.0
        if self._started_at_monotonic is not None:
            elapsed = _wa().time.monotonic() - self._started_at_monotonic
        self.duration = _wa()._format_duration(elapsed)
        self.updated_at = _wa().datetime.now().isoformat()

    def _extend_preview(self, text: str) -> None:
        self._preview, self._preview_has_more = extend_preview(self._preview_words, text)

    def append_final_text(self, text: str) -> bool:
        """Append one final segment; return whether it became transcript text."""
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        # Avoid repeats from some providers.
        if self._last_segment == cleaned:
            return False
        if not self.content and not self._pending_content_segments:
            self.content = cleaned
        else:
            self._pending_content_segments.append(cleaned)
        self._last_segment = cleaned
        if not self._preview_has_more:
            self._extend_preview(cleaned)
        self.updated_at = _wa().datetime.now().isoformat()
        return True

    def replace_content(self, text: str) -> None:
        self.content = ""
        self._pending_content_segments.clear()
        self._last_segment = ""
        self._preview = ""
        self._preview_words.clear()
        self._preview_has_more = False
        self.append_final_text(text)

    def fail_media(self, public_message: str, *, step: str = "Failed") -> None:
        """Keep application-authored recovery information out of speech, preview, export and search."""
        self.status = "failed"
        self.step = step
        self.media_error = public_message
        self.updated_at = _wa().datetime.now().isoformat()

    def reset_transcription_attempt(self) -> None:
        """Discard provider output that belongs to an unsuccessful attempt."""
        self._queued_retry = None
        self._job_claim_lost = False
        self._job_claim = None
        self._queued_stop = None
        self._media_progress = MediaProgress()
        self.media_error = ""
        self.replace_content("")
        self.summary = ""
        self.summary_format = "markdown"
        self.summary_status = "idle"
        self.summary_error = ""
        self.summary_updated_at = ""
        self._youtube_stt_provider_used = ""
        self._persistence_failed = False


class TranscriptProjectionConflict(RuntimeError):
    """A competing durable transition made this history write obsolete."""


class TranscriptPersistenceError(RuntimeError):
    """Raised when a critical transcript save cannot be confirmed."""


@dataclass(frozen=True, slots=True)
class _BackgroundJobEnqueueResult:
    job_id: str
    commit_state: Literal["committed", "not_committed", "unknown"]


class _BackgroundCleanupOutcome(str, Enum):  # noqa: UP042
    COMPLETE = "complete"
    DURABLE_PENDING = "durable_pending"
    FAILED = "failed"


class ProviderResultReconciliationRequired(RuntimeError):
    """A completed provider result must not be replayed automatically."""

    provider_request_may_be_committed = True
    provider_result_attempt_id: str

    def __init__(self, provider: str) -> None:
        self.provider = str(provider or "provider").strip().lower()[:48] or "provider"
        super().__init__(f"{self.provider} returned a result; automatic provider replay is disabled")


def _meeting_analysis_failure_details(exc: Exception) -> tuple[str, str]:
    """Return stable public recovery details without exposing provider internals."""

    if isinstance(exc, ProviderTransportError) and exc.provider == "gemini" and exc.code == "authentication_error":
        return (
            "meeting_analysis_provider_auth",
            "Gemini rejected the API key. Check or replace the Gemini key in Settings.",
        )
    public_code = str(getattr(exc, "meeting_analysis_error_code", "") or "")
    if public_code == "meeting_analysis_incomplete_response":
        return (
            public_code,
            "The AI service did not return a complete meeting brief. "
            "Your transcript, recording, speaker names, and notes are safe.",
        )
    if isinstance(exc, TimeoutError) or "timed out" in str(exc).casefold():
        return (
            "meeting_analysis_timeout",
            "The AI service took too long to complete the meeting brief. "
            "Your transcript, recording, speaker names, and notes are safe.",
        )
    return (
        "meeting_analysis_failed",
        "Scriber could not complete the meeting brief. Your transcript, recording, speaker names, and notes are safe.",
    )


def _meeting_analysis_fallback_status(model: str, reason: str) -> str:
    if str(model).startswith("gemini-") and reason == "authentication_error":
        return "Gemini API key was rejected; continuing with OpenRouter fallback"
    return "Selected AI model failed; continuing with OpenRouter fallback"


_SAFE_PERSISTED_MEETING_ANALYSIS_ERROR_CODES = frozenset(
    {
        "meeting_analysis_incomplete_response",
        "meeting_analysis_timeout",
        "meeting_analysis_failed",
        "meeting_analysis_provider_auth",
        "process_interrupted_during_analysis",
    }
)


def _persisted_meeting_analysis_failure_details(meeting: Mapping[str, Any]) -> tuple[str, str]:
    """Project only known-safe persisted Meeting errors into import recovery."""

    code = str(meeting.get("errorCode") or "").strip()
    message = str(meeting.get("errorMessage") or "").strip()
    if code in _SAFE_PERSISTED_MEETING_ANALYSIS_ERROR_CODES and message:
        return code, message[:1_000]
    return (
        "meeting_analysis_failed",
        "The canonical transcript is intact, but Meeting analysis must be retried.",
    )


def _retry_error_after_provider_result(
    provider: str,
    error: Exception,
    *,
    provider_result_received: bool,
    provider_result_attempt_id: str = "",
) -> Exception:
    """Preserve no-replay errors once billable provider work completed."""

    if not provider_result_received or getattr(error, "provider_request_may_be_committed", False):
        return error
    attempt_id = str(provider_result_attempt_id or "").strip()
    try:
        # Preserve the actionable error type/message for UI and diagnostics;
        # the marker changes only automatic retry policy.
        error.provider_request_may_be_committed = True  # type: ignore[attr-defined]
        if attempt_id:
            error.provider_result_attempt_id = attempt_id  # type: ignore[attr-defined]
        return error
    except AttributeError, TypeError:
        wrapped = ProviderResultReconciliationRequired(provider)
        if attempt_id:
            wrapped.provider_result_attempt_id = attempt_id
        wrapped.__cause__ = error
        return wrapped


class _LiveMicStartAborted(RuntimeError):
    """Internal control flow for a user-cancelled in-flight start transition."""


def _audio_admission_lock(controller: Any) -> asyncio.Lock:
    """Return the one process-local lock shared by every native audio claimant.

    A few focused API tests construct lightweight controllers without running
    ``ScriberWebController.__init__``.  Creating the lock lazily keeps those
    controllers on the same admission path instead of giving each endpoint a
    private fallback lock.
    """

    lock = getattr(controller, "_listening_lock", None)
    if lock is None:
        lock = asyncio.Lock()
        controller._listening_lock = lock
    return lock


_AUDIO_ADMISSION_TTL_SECONDS = 60.0


_AUDIO_ADMISSION_HEARTBEAT_SECONDS = 15.0


def _audio_admission_owner(controller: Any) -> AudioAdmissionOwner:
    """Return the one owner of this controller's native-audio lease.

    Created lazily for the same reason the admission lock is: a few focused API
    tests build lightweight controllers without running
    ``ScriberWebController.__init__``, and they belong on the same admission
    path rather than on a private fallback.

    Claim storage remains on controller through accessors below. Lease policy,
    renewal tasks, loss handling, and retries remain private to deep owner.
    """

    owner = getattr(controller, "_audio_admission", None)
    if isinstance(owner, AudioAdmissionOwner):
        return owner

    def _set_claim(claim: AudioAdmissionClaim | None) -> None:
        previous = getattr(controller, "_persistent_audio_claim", None)
        controller._persistent_audio_claim = claim
        pending = getattr(controller, "_pending_live_mic_native_cleanup", None)
        if (
            claim is None
            and pending is not None
            and previous is not None
            and previous.owner_kind == "live_mic"
            and previous.owner_id == pending[0]
        ):
            # The owner invokes this only after its durable release settles.
            # Keep the retry reference across a failed release after native
            # stop, including the owner's own lease-loss cleanup path.
            controller._pending_live_mic_native_cleanup = None
            controller._schedule_state_snapshot_broadcast()

    async def _default_loss_handler(claim: AudioAdmissionClaim, reason: str) -> None:
        if claim.owner_kind == "live_mic":
            emergency_stop = getattr(controller, "_emergency_stop_pipeline", None)
            if not callable(emergency_stop):
                raise RuntimeError("Live Mic native-audio cleanup is unavailable")
            stopped = await emergency_stop(
                session_id=claim.owner_id,
                release_audio_claim=False,
            )
            if stopped is not True:
                raise RuntimeError("Live Mic pipeline stop was not confirmed")
            return
        if claim.owner_kind == "meeting":
            registry = _wa()._meeting_capture_ownership_registry(controller)
            ownership = registry.get(claim.owner_id)
            if ownership is None:
                meeting = await to_thread_cancellation_barrier(
                    controller._meeting_store.get,
                    claim.owner_id,
                )
                raw_metadata = meeting.get("captureMetadata")
                metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
                state = str(meeting.get("state") or "")
                ownership = _MeetingCaptureOwnership(
                    failure_state="interrupted",
                    meeting_id=claim.owner_id,
                    capture_id=str(metadata.get("captureId") or ""),
                    native_capture_started=state in {"starting", "recording", "stopping"},
                    recorder=getattr(controller, "_meeting_recorders", {}).get(claim.owner_id),
                    live_transcriber=getattr(controller, "_meeting_live_transcribers", {}).get(claim.owner_id),
                    resume_prewarm=True,
                )
                ownership.identity_settled.set()
                registry[claim.owner_id] = ownership
            await _wa()._settle_meeting_capture_after_audio_loss(
                controller,
                ownership,
                reason=reason,
            )
            return
        raise RuntimeError(f"No native-audio loss handler is bound for {claim.owner_kind} ({reason})")

    owner = AudioAdmissionOwner(
        resolve_admission=lambda: _wa()._persistent_audio_admission(controller),
        get_claim=lambda: getattr(controller, "_persistent_audio_claim", None),
        set_claim=_set_claim,
        is_shutting_down=lambda: bool(getattr(controller, "_shutting_down", False)),
        loss_handler=_default_loss_handler,
        ttl_seconds=_AUDIO_ADMISSION_TTL_SECONDS,
        heartbeat_seconds=_AUDIO_ADMISSION_HEARTBEAT_SECONDS,
    )
    controller._audio_admission = owner
    return owner


def _persistent_audio_admission(controller: Any) -> tuple[AudioAdmissionStore, str]:
    """Resolve this controller's lease store and stable controller identity.

    Kept as the primitive rather than folded into the owner: it is the seam
    focused tests substitute to drive store-level races, and the owner resolves
    through it on every use so a substitution still takes effect.
    """

    store = getattr(controller, "_audio_admission_store", None)
    if store is None:
        store = AudioAdmissionStore(Path(_wa().db._DB_PATH))
        store.initialize()
        controller._audio_admission_store = store
    controller_id = str(getattr(controller, "_audio_controller_id", "") or "")
    if not controller_id:
        controller_id = f"controller-{_wa().os.getpid()}-{uuid4().hex}"
        controller._audio_controller_id = controller_id
    return store, controller_id


def _meeting_audio_claim(controller: Any, meeting_id: str) -> AudioAdmissionClaim | None:
    """Return only the process claim owned by this exact Meeting."""

    return _wa()._audio_admission_owner(controller).meeting_claim(meeting_id)


async def _claim_persistent_audio(
    controller: Any,
    *,
    owner_kind: str,
    owner_id: str,
    heartbeat: bool = True,
    loss_handler: AudioAdmissionLossHandler | None = None,
) -> AudioAdmissionClaim:
    return (
        await _wa()
        ._audio_admission_owner(controller)
        .acquire(
            owner_kind=owner_kind,
            owner_id=owner_id,
            heartbeat=heartbeat,
            loss_handler=loss_handler,
        )
    )


async def _transfer_persistent_audio_claim(
    controller: Any, claim: AudioAdmissionClaim, *, owner_id: str
) -> AudioAdmissionClaim:
    return await _wa()._audio_admission_owner(controller).transfer(claim, owner_id=owner_id)


async def _release_persistent_audio(controller: Any, claim: AudioAdmissionClaim | None = None) -> bool:
    return await _wa()._audio_admission_owner(controller).release(claim)


_MEETING_STOP_RESPONSE_TIMEOUT_SECONDS = 30.0


async def _retry_meeting_stop_store_operation(controller: Any, operation: Callable[[], Awaitable[Any]]) -> Any:
    """Retain stop ownership while SQLite's writer is temporarily unavailable.

    The owning supervisor outlives the bounded HTTP wait. Only a confirmed
    SQLite busy/locked result can be retried; uncertain native operations and
    provider calls never pass through this boundary.
    """
    attempts = 0
    while True:
        if getattr(controller, "_shutting_down", False):
            # Finish the in-flight SQLite call, then leave durable stopping
            # ownership to startup recovery instead of holding shutdown open.
            raise asyncio.CancelledError("Meeting stop settlement interrupted by backend shutdown")
        try:
            result, pending_cancel = await await_with_delayed_cancellation(operation())
            if pending_cancel is not None:
                raise pending_cancel
            return result
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            attempts += 1
            if attempts == 1:
                _wa().logger.warning("Meeting stop is waiting for the local database writer")
            await asyncio.sleep(min(2.0, 0.25 * attempts))


async def _foreign_persistent_audio_claim(controller: Any) -> AudioAdmissionClaim | None:
    return await _wa()._audio_admission_owner(controller).foreign_claim()


async def _active_meeting_audio_conflict(
    controller: Any,
    *,
    allow_meeting_id: str | None = None,
) -> dict[str, Any] | None:
    """Read the durable Meeting ownership claim while admission is locked."""

    active = await asyncio.to_thread(controller._meeting_store.active)
    if active is None or str(active.get("id") or "") == str(allow_meeting_id or ""):
        return None
    return active


class _ControllerVoiceEnrollmentAdmission:
    """Adapt global controller state to the Voice Library's two-step lease.

    The route domain owns enrollment behaviour. This adapter owns the one
    composition concern it cannot: atomically checking every native-audio user,
    reflecting the active flag, and releasing the durable lease only after the
    shell has definitely stopped capture.
    """

    def __init__(self, controller: Any) -> None:
        self._controller = controller

    async def _settle_local_capture_state(self) -> None:
        controller = self._controller
        async with _audio_admission_lock(controller):
            was_active = bool(getattr(controller, "_voice_enrollment_active", False))
            controller._voice_enrollment_active = False
        if not was_active:
            return
        controller._resume_idle_mic_prewarm_after_capture()
        await controller.broadcast(state_event(controller.get_state()))

    async def acquire(
        self,
        *,
        owner_id: str,
        loss_handler: VoiceEnrollmentLossHandler,
    ) -> VoiceEnrollmentAdmission:
        controller = self._controller
        async with _audio_admission_lock(controller):
            if controller._is_listening or controller._is_stopping:
                raise VoiceEnrollmentUnavailable("Stop Live Mic before recording a voice sample.")
            if await _active_meeting_audio_conflict(controller) is not None:
                raise VoiceEnrollmentUnavailable("Finish the active meeting before recording a voice sample.")
            if controller._meeting_device_test_active:
                raise VoiceEnrollmentUnavailable("Wait for the Meeting device test to finish.")
            if bool(getattr(controller, "_voice_enrollment_active", False)):
                raise VoiceEnrollmentUnavailable("A Voice Library sample is already being recorded.")

            async def settle_loss(_claim: AudioAdmissionClaim, reason: str) -> None:
                await loss_handler(reason)
                await self._settle_local_capture_state()

            try:
                claim, pending_cancel = await await_with_delayed_cancellation(
                    _wa()._claim_persistent_audio(
                        controller,
                        owner_kind="voice_enrollment",
                        owner_id=owner_id,
                        heartbeat=True,
                        loss_handler=settle_loss,
                    )
                )
            except AudioAdmissionConflict as exc:
                raise VoiceEnrollmentUnavailable("Another Scriber window is using the microphone.") from exc
            controller._voice_enrollment_active = True
            return VoiceEnrollmentAdmission(
                claim=claim,
                pending_cancellation=pending_cancel,
            )

    async def prepare_capture(self) -> None:
        controller = self._controller
        await controller.broadcast(state_event(controller.get_state()))
        await controller._pause_idle_mic_prewarm_for_capture()

    async def release(
        self,
        admission: VoiceEnrollmentAdmission,
        *,
        native_capture_released: bool,
    ) -> None:
        if not native_capture_released:
            return
        controller = self._controller
        try:
            await self._settle_local_capture_state()
        except Exception as exc:
            _wa().logger.warning("Voice Library admission cleanup failed: {}", type(exc).__name__)
        try:
            await _wa()._release_persistent_audio(controller, admission.claim)
        except Exception as exc:
            _wa().logger.warning("Voice Library lease cleanup failed: {}", type(exc).__name__)


def _voice_enrollment_admission(controller: Any) -> _ControllerVoiceEnrollmentAdmission:
    admission = getattr(controller, "_voice_enrollment_admission", None)
    if not isinstance(admission, _ControllerVoiceEnrollmentAdmission):
        admission = _ControllerVoiceEnrollmentAdmission(controller)
        controller._voice_enrollment_admission = admission
    return admission
