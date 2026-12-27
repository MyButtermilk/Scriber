"""Canonical transcript artifact leases/commits and file upload/transcription runners."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any, TypedDict
from uuid import uuid4

from src.api.file_transcription_routes import FileProviderUnavailable, FileUploadPlan
from src.api.upload_policy import file_upload_limits
from src.audio_prepare import PreparedProviderAudio
from src.core.error_diagnostics import exception_diagnostics
from src.core.error_taxonomy import ErrorCategory, classify_error_message
from src.core.media_progress import (
    MediaPhase,
    MediaProgress,
    MediaUnit,
    PartProgressCallback,
    estimate_transcription_seconds,
)
from src.core.provider_errors import OnnxModelMissing, ProviderTransportError
from src.core.ws_contracts import transcript_progress_event
from src.data.import_identity import DuplicateCheckUnavailable, DuplicateImport, ImportAdmissionPending, ImportSource
from src.data.job_store import JobStore, JobType
from src.data.transcript_artifact_store import (
    ArtifactConflict,
    ArtifactInputDraft,
    AttemptRecord,
    AttemptState,
    RecoveryBundle,
    SourceAssetState,
    StageUnit,
)
from src.data.transcription_part_store import DurableTranscriptionCheckpoint, TranscriptionPartOutcomeUnknown
from src.runtime.cancellation import await_with_delayed_cancellation, remove_tree, to_thread_cancellation_barrier
from src.runtime.provider_http import ProviderRequestAcceptanceUnknown
from src.transcript_artifacts import (
    FrozenTranscriptionRoute,
    canonical_drafts,
    duration_label_to_ms,
    stage_units_from_local_segments,
    stage_units_from_provider,
)
from src.web_api_helpers import _TranscriptionValidationError
from src.web_api_models import TranscriptPersistenceError, TranscriptRecord
from src.youtube_download import YouTubeDownloadError


class _ProviderTranscript(TypedDict):
    transcript_text: str
    units: tuple[StageUnit, ...]
    evidence: dict[str, Any]


_PROVIDER_STEPS: tuple[tuple[str, MediaPhase, str], ...] = (
    ("Preparing", "preparing", "preparing"),
    ("Loading model", "preparing", "preparing"),
    ("Uploading", "uploading", "uploading"),
    ("Processing", "transcribing", "provider_processing"),
    ("Transcribing", "transcribing", "transcribing"),
    ("Retrieving", "transcribing", "retrieving"),
    ("Complete", "finalizing", "provider_completed"),
    ("Waiting before retrying", "retrying", ""),
)


def _wa() -> Any:
    return sys.modules["src.web_api"]


_IMPORT_SETTLE_DELAYS = (0.0, 0.02, 0.05, 0.1, 0.2, 0.4)


async def _check_settled_import(store: JobStore, operation: Callable[..., None]) -> None:
    lookup = store.separate_import_lookup(_wa().db._DB_PATH)
    if lookup is not None:
        operation = partial(operation, job_lookup=lookup)
    # Independent controllers do not share the resume lock. Only retry a
    # provisional Queued parent, after its SQLite transaction has unwound.
    for delay in _IMPORT_SETTLE_DELAYS:
        if delay:
            await asyncio.sleep(delay)
        try:
            await asyncio.to_thread(operation)
            return
        except ImportAdmissionPending:
            continue
    raise DuplicateCheckUnavailable()


class _WebApiFileMediaMixin:
    """Canonical transcript artifact leases/commits and file upload/transcription runners."""

    def _publish_media_progress(
        self,
        rec: TranscriptRecord,
        phase: MediaPhase,
        *,
        unit: MediaUnit | None = None,
        completed: int | None = None,
        total: int | None = None,
        eta_seconds: int | None = None,
    ) -> None:
        """Publish a changed measurement without touching history, SQLite or provider ownership."""
        if not rec.media_progress_active:
            return
        try:
            sample = rec._media_progress.update(
                phase, unit=unit, completed=completed, total=total, eta_seconds=eta_seconds
            )
            if sample and getattr(self, "_client_count", 0):
                self._enqueue_control_broadcast(
                    transcript_progress_event(transcript_id=rec.id, transcript_type=rec.type, progress=sample)
                )
        except Exception as exc:
            _wa().logger.debug("Skipping media progress update: {}", type(exc).__name__)

    async def _estimate_media_transcription(
        self,
        rec: TranscriptRecord,
        progress: MediaProgress,
        route: FrozenTranscriptionRoute,
        duration_seconds: float,
        started: float,
    ) -> None:
        """Optional, detached lookup. Never delay a job or reuse a previous attempt's estimate."""

        def estimate() -> float | None:
            timings = self._transcript_artifacts.recent_file_timings(route.snapshot_draft())
            return estimate_transcription_seconds(
                duration_seconds,
                ((_wa()._resolved_media_duration_seconds(None, label), elapsed) for label, elapsed in timings),
            )

        try:
            async with asyncio.timeout(0.25):
                expected = await asyncio.to_thread(estimate)
        except Exception:
            return
        sample = progress.sample
        if (
            expected is None
            or rec._media_progress is not progress
            or not rec.media_progress_active
            or sample is None
            or sample.phase not in ("transcribing", "uploading", "preparing")
            or sample.completed
        ):
            return
        progress.estimated_finish = started + expected
        if sample.phase == "transcribing":
            self._publish_media_progress(
                rec, "transcribing", unit=sample.unit, completed=sample.completed, total=sample.total
            )

    def _media_provider_callbacks(
        self, rec: TranscriptRecord, route: FrozenTranscriptionRoute, duration_seconds: float, attempt: AttemptRecord
    ) -> tuple[Callable[[str], None], PartProgressCallback]:
        """Share legacy labels and structured, attempt-scoped measurements across both media workflows."""
        progress = rec._media_progress
        if rec.media_progress_active:
            rec.step = "Transcribing..."
            rec.updated_at = _wa().datetime.now().isoformat()
            self._publish_media_progress(rec, "transcribing")
            if duration_seconds > 0 and getattr(attempt, "attempt_number", None) == 1:
                self._spawn_detached(
                    self._estimate_media_transcription(rec, progress, route, duration_seconds, time.monotonic()),
                    name="media_transcription_estimate",
                )
        stages: set[str] = set()
        last_parts: tuple[int, int] | None = None

        def active() -> bool:
            return (
                rec._media_progress is progress
                and rec.media_progress_active
                and (progress.sample is None or progress.sample.phase not in ("finalizing", "speakers"))
            )

        def apply_step(step: str) -> None:
            if not active() or not isinstance(step, str) or not step:
                return
            rec.step = step
            rec.updated_at = _wa().datetime.now().isoformat()
            for prefix, phase, stage in _PROVIDER_STEPS:
                if not step.startswith(prefix):
                    continue
                if phase == "transcribing" and last_parts:
                    # Preserve the measured count through a provider's internal backoff.
                    # Repeated labels must not erase a fresh part ETA.
                    if progress.sample is None or progress.sample.unit != "parts":
                        self._publish_media_progress(
                            rec, phase, unit="parts", completed=last_parts[0], total=last_parts[1]
                        )
                else:
                    self._publish_media_progress(rec, phase)
                if rec.type == "file" and stage and stage not in stages:
                    stages.add(stage)
                    self._emit_workflow_event(
                        message="File transcription progress",
                        event="file.progress",
                        workflow="file",
                        stage=stage,
                        record=rec,
                        provider=route.provider,
                        outcome="progress",
                    )
                break

        def on_progress(step: str) -> None:
            # Some local providers call back from their worker thread.
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is self._loop:
                apply_step(step)
            elif not self._loop.is_closed():
                self._loop.call_soon_threadsafe(apply_step, step)

        def on_parts(completed: int, total: int, eta: int | None) -> None:
            nonlocal last_parts
            if active():
                last_parts = completed, total
                self._publish_media_progress(
                    rec, "transcribing", unit="parts", completed=completed, total=total, eta_seconds=eta
                )

        return on_progress, on_parts

    def _begin_transcript_artifact(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
        *,
        recovery_attempt_id: str | None = None,
    ) -> tuple[AttemptRecord, str, RecoveryBundle | None]:
        """Claim persisted evidence or create one fully frozen provider attempt."""
        owner = f"web-{_wa().os.getpid()}-{uuid4().hex}"
        allow_unbound_recovery = rec.id not in self._job_ids_by_transcript
        recovered = (
            self._transcript_artifacts.get_recovery_bundle(recovery_attempt_id)
            if recovery_attempt_id
            else (
                self._transcript_artifacts.latest_recoverable_for_transcript(rec.id) if allow_unbound_recovery else None
            )
        )
        if recovered is not None:
            if recovered.attempt.transcript_id != rec.id:
                raise TranscriptPersistenceError("Provider-result attempt is bound to a different transcript")
            claimed = self._transcript_artifacts.claim_recovery_bundle(
                recovered.attempt.id,
                owner=owner,
                expected_version=recovered.attempt.state_version,
                ttl_seconds=_wa()._TRANSCRIPT_ARTIFACT_LEASE_TTL_SECONDS,
                write_guard=partial(self._job_store.guard_running_write, rec.id, rec._job_claim)
                if rec._job_claim is not None
                else None,
            )
            if claimed.stage_result.units and claimed.stage_result.transcript_text.strip():
                return claimed.attempt, owner, claimed
            # Older/ambiguous failures may have persisted an empty normalized
            # response. It is not useful paid evidence and must never poison all
            # future attempts for this transcript.
            self._transcript_artifacts.transition_attempt(
                claimed.attempt.id,
                expected_state=claimed.attempt.state,
                expected_version=claimed.attempt.state_version,
                new_state=AttemptState.FAILED,
                lease_owner=owner,
                error_code="empty_provider_result",
                error_message="Provider returned no transcript text.",
            )
            owner = f"web-{_wa().os.getpid()}-{uuid4().hex}"

        attempt = self._transcript_artifacts.create_attempt(
            transcript_id=rec.id,
            workload=route.workload,
        )
        self._transcript_artifacts.persist_route_snapshot(attempt.id, route.snapshot_draft())
        attempt = self._transcript_artifacts.acquire_attempt_lease(
            attempt.id,
            owner=owner,
            expected_version=attempt.state_version,
            ttl_seconds=_wa()._TRANSCRIPT_ARTIFACT_LEASE_TTL_SECONDS,
        )
        for expected, target in (
            (AttemptState.QUEUED, AttemptState.RESOLVING_SOURCE),
            (AttemptState.RESOLVING_SOURCE, AttemptState.SOURCE_READY),
            (AttemptState.SOURCE_READY, AttemptState.TRANSCRIBING),
        ):
            attempt = self._transcript_artifacts.transition_attempt(
                attempt.id,
                expected_state=expected,
                expected_version=attempt.state_version,
                new_state=target,
                lease_owner=owner,
            )
        return attempt, owner, None

    async def _begin_transcript_artifact_async(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
        *,
        recovery_attempt_id: str | None = None,
    ) -> tuple[AttemptRecord, str, RecoveryBundle | None]:
        """Run the complete attempt-claim transaction outside the aiohttp loop."""
        begin_worker = (
            asyncio.to_thread(
                self._begin_transcript_artifact,
                rec,
                route,
                recovery_attempt_id=recovery_attempt_id,
            )
            if recovery_attempt_id
            else asyncio.to_thread(self._begin_transcript_artifact, rec, route)
        )
        result, pending_cancel = await await_with_delayed_cancellation(begin_worker)
        if pending_cancel is not None:
            attempt, owner, _recovery = result
            await to_thread_cancellation_barrier(
                self._terminate_artifact_attempt_before_result,
                attempt,
                owner=owner,
                canceled=True,
            )
            raise pending_cancel
        return result

    async def check_import_duplicate(self, source: ImportSource) -> None:
        """Check the durable history without warming the provider or loading transcript text."""
        await _check_settled_import(self._job_store, partial(_wa().db.check_import_duplicate, source))

    async def _ensure_artifact_transcript_row(
        self, rec: TranscriptRecord, *, import_source: ImportSource | None = None, create_only: bool = False
    ) -> None:
        """Persist the FK parent. A new podcast admission may only insert its reserved ID."""
        reservation = {"create_only": True} if create_only else {}
        last_error: Exception | None = None
        for delay in _wa()._TRANSCRIPT_PERSIST_RETRY_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            try:
                snapshot = rec.to_public(include_content=True)
                if import_source is None:
                    await asyncio.to_thread(_wa().db.save_transcript, snapshot, **reservation)
                else:
                    await _check_settled_import(
                        self._job_store,
                        partial(_wa().db.save_transcript, snapshot, import_source=import_source, **reservation),
                    )
                rec._persistence_failed = False
                return
            except _wa().db.TranscriptAlreadyExists:
                raise TranscriptPersistenceError("The podcast transcript already exists") from None
            except DuplicateImport, DuplicateCheckUnavailable:
                raise
            except Exception as exc:
                last_error = exc
        rec._persistence_failed = True
        raise TranscriptPersistenceError(
            f"Failed to create transcript artifact parent row: {last_error}"
        ) from last_error

    async def _await_with_artifact_lease(
        self,
        awaitable: Awaitable[Any],
        *,
        attempt: AttemptRecord,
        owner: str,
    ) -> Any:
        """Keep a provider attempt owned while its immutable route is executing."""
        stop = asyncio.Event()

        async def heartbeat() -> None:
            while True:
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=_wa()._TRANSCRIPT_ARTIFACT_LEASE_HEARTBEAT_SECONDS,
                    )
                    return
                except TimeoutError:
                    pass
                renewed = False
                for retry_index, delay_seconds in enumerate(_wa()._TRANSCRIPT_ARTIFACT_LEASE_RETRY_DELAYS_SECONDS):
                    if delay_seconds:
                        await asyncio.sleep(delay_seconds)
                    try:
                        # Provider completion changes ``state_version`` when its
                        # durable result enters ``provider_result_ready``. Fetch
                        # the live record on every renewal so one heartbeat can
                        # protect source preparation, provider work, and local
                        # post-processing across that transition.
                        current = await asyncio.to_thread(
                            self._transcript_artifacts.require_attempt,
                            attempt.id,
                        )
                        if current.lease_owner != owner or current.state in {
                            AttemptState.COMPLETED,
                            AttemptState.SUPERSEDED,
                            AttemptState.FAILED,
                            AttemptState.CANCELED,
                        }:
                            return
                        await asyncio.to_thread(
                            self._transcript_artifacts.renew_attempt_lease,
                            attempt.id,
                            owner=owner,
                            expected_version=current.state_version,
                            ttl_seconds=_wa()._TRANSCRIPT_ARTIFACT_LEASE_TTL_SECONDS,
                        )
                        renewed = True
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        remaining = len(_wa()._TRANSCRIPT_ARTIFACT_LEASE_RETRY_DELAYS_SECONDS) - retry_index - 1
                        log = _wa().logger.warning if remaining else _wa().logger.error
                        log(
                            "Transcript attempt lease heartbeat failed ({} retries remain): {}: {}",
                            remaining,
                            type(exc).__name__,
                            exc,
                        )
                if not renewed:
                    # A transient SQLite/CAS race should not permanently turn
                    # off protection. The next interval remains inside the
                    # normal lease window and retries from fresh state.
                    continue

        heartbeat_task = asyncio.create_task(heartbeat(), name=f"artifact_lease_{attempt.id}")
        try:
            return await awaitable
        finally:
            stop.set()
            await asyncio.gather(heartbeat_task, return_exceptions=True)

    def _start_transcript_artifact_lease_guard(
        self,
        *,
        attempt: AttemptRecord,
        owner: str,
    ) -> tuple[asyncio.Event, asyncio.Task[Any]]:
        """Protect one attempt continuously across all long workflow phases."""
        stop = asyncio.Event()
        task = asyncio.create_task(
            self._await_with_artifact_lease(
                stop.wait(),
                attempt=attempt,
                owner=owner,
            ),
            name=f"artifact_lease_guard_{attempt.id}",
        )
        return stop, task

    @staticmethod
    async def _stop_transcript_artifact_lease_guard(
        stop: asyncio.Event,
        task: asyncio.Task[Any],
    ) -> None:
        stop.set()
        await asyncio.gather(task, return_exceptions=True)

    def _terminate_artifact_attempt_before_result(
        self,
        attempt: AttemptRecord,
        *,
        owner: str,
        canceled: bool,
    ) -> None:
        """Best-effort terminal CAS for work that produced no durable stage result."""
        try:
            current = self._transcript_artifacts.require_attempt(attempt.id)
            if current.state not in {
                AttemptState.QUEUED,
                AttemptState.RESOLVING_SOURCE,
                AttemptState.SOURCE_READY,
                AttemptState.TRANSCRIBING,
            }:
                if (
                    current.state
                    not in {
                        AttemptState.COMPLETED,
                        AttemptState.SUPERSEDED,
                        AttemptState.FAILED,
                        AttemptState.CANCELED,
                    }
                    and current.lease_owner == owner
                ):
                    # Provider evidence is durable and recoverable. Do not mark
                    # it canceled, but do release ownership immediately instead
                    # of forcing recovery to wait for lease expiry.
                    self._transcript_artifacts.release_attempt_lease(
                        current.id,
                        owner=owner,
                        expected_version=current.state_version,
                    )
                return
            self._transcript_artifacts.transition_attempt(
                current.id,
                expected_state=current.state,
                expected_version=current.state_version,
                new_state=AttemptState.CANCELED if canceled else AttemptState.FAILED,
                lease_owner=owner,
                error_code="canceled" if canceled else "provider_work_failed",
                error_message=(
                    "Transcription was canceled before a provider result was durable."
                    if canceled
                    else "Provider work ended before a normalized result was durable."
                ),
            )
        except Exception as exc:
            _wa().logger.debug("Could not finalize pre-result transcript attempt: {}", exc)

    async def _terminate_artifact_attempt_before_result_async(
        self,
        attempt: AttemptRecord,
        *,
        owner: str,
        canceled: bool,
    ) -> None:
        await to_thread_cancellation_barrier(
            self._terminate_artifact_attempt_before_result,
            attempt,
            owner=owner,
            canceled=canceled,
        )

    def _commit_transcript_artifact(
        self,
        rec: TranscriptRecord,
        *,
        attempt: AttemptRecord,
        owner: str,
        transcript_text: str,
        units: Sequence[Any],
        evidence: Mapping[str, Any],
        source_asset_id: str = "",
        compatibility_duration: str | None = None,
    ) -> str:
        """Persist provider evidence and atomically advance the canonical head."""
        if attempt.state == AttemptState.TRANSCRIBING and (not str(transcript_text or "").strip() or not units):
            snapshot = self._transcript_artifacts.get_route_snapshot(attempt.id)
            _wa()._raise_empty_transcript(
                snapshot.provider if snapshot is not None else "provider",
                f"{attempt.workload} transcription",
            )
        if attempt.state == AttemptState.TRANSCRIBING:
            stage, attempt = self._transcript_artifacts.persist_stage_result(
                attempt.id,
                expected_version=attempt.state_version,
                transcript_text=transcript_text,
                units=units,
                evidence=evidence,
                lease_owner=owner,
            )
        else:
            stage = self._transcript_artifacts.get_stage_result(attempt.id)
            if stage is None:
                raise ArtifactConflict("Recoverable attempt is missing provider evidence.")
            if not units:
                units = stage.units

        if not str(stage.transcript_text or transcript_text or "").strip() or not units:
            snapshot = self._transcript_artifacts.get_route_snapshot(attempt.id)
            _wa()._raise_empty_transcript(
                snapshot.provider if snapshot is not None else "provider",
                f"{attempt.workload} transcription",
            )

        if attempt.state in {AttemptState.PROVIDER_RESULT_READY, AttemptState.DIARIZING}:
            attempt = self._transcript_artifacts.transition_attempt(
                attempt.id,
                expected_state=attempt.state,
                expected_version=attempt.state_version,
                new_state=AttemptState.CANONICALIZING,
                lease_owner=owner,
            )
        if attempt.state == AttemptState.CANONICALIZING:
            attempt = self._transcript_artifacts.transition_attempt(
                attempt.id,
                expected_state=AttemptState.CANONICALIZING,
                expected_version=attempt.state_version,
                new_state=AttemptState.COMMITTING,
                lease_owner=owner,
            )
        if attempt.state != AttemptState.COMMITTING:
            raise ArtifactConflict(f"Attempt cannot commit from state {attempt.state.value}.")

        inputs: list[ArtifactInputDraft] = []
        if source_asset_id:
            source_asset = self._transcript_artifacts.get_source_asset(source_asset_id)
            if source_asset is not None:
                inputs.append(
                    ArtifactInputDraft(
                        "source_asset",
                        source_asset.id,
                        source_asset.sha256,
                        {"assetKind": source_asset.asset_kind},
                    )
                )
        result = self._transcript_artifacts.commit_canonical_artifact(
            attempt.id,
            write_guard=partial(self._job_store.guard_running_write, rec.id, rec._job_claim)
            if rec._job_claim is not None
            else None,
            expected_attempt_version=attempt.state_version,
            expected_head_generation=attempt.expected_head_generation,
            segments=canonical_drafts(units),
            duration=(
                compatibility_duration
                or _wa()._resolved_artifact_duration_label(
                    rec.duration,
                    units,
                    evidence,
                )
            ),
            inputs=inputs,
            lease_owner=owner,
        )
        artifact = result.artifact
        if artifact is None and result.head is not None:
            artifact = self._transcript_artifacts.get_artifact(result.head.artifact_id)
        if artifact is None:
            raise ArtifactConflict("Canonical commit produced no readable artifact.")
        return self._transcript_artifacts.render_legacy_content(artifact.segments)

    async def _commit_transcript_artifact_async(
        self,
        rec: TranscriptRecord,
        **kwargs: Any,
    ) -> str:
        """Observe a started canonical commit through its durable transaction boundary."""
        resolved_duration = _wa()._resolved_artifact_duration_label(
            rec.duration,
            kwargs.get("units", ()),
            kwargs.get("evidence", {}),
        )
        rendered, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(
                self._commit_transcript_artifact,
                rec,
                compatibility_duration=resolved_duration,
                **kwargs,
            )
        )
        # Keep mutable TranscriptRecord ownership on the event-loop thread.
        rec.duration = resolved_duration
        rec.replace_content(rendered)
        if pending_cancel is not None:
            # The canonical head is already committed. Completing projection is
            # safer than reporting a canceled job whose transcript is durable.
            _wa().logger.debug("Cancellation arrived after canonical transcript commit; completing job")
        return rendered

    def _persist_provider_stage_before_local_diarization(
        self,
        *,
        attempt: AttemptRecord,
        owner: str,
        transcript_text: str,
        units: Sequence[Any],
        evidence: Mapping[str, Any],
    ) -> AttemptRecord:
        if not str(transcript_text or "").strip() or not units:
            snapshot = self._transcript_artifacts.get_route_snapshot(attempt.id)
            _wa()._raise_empty_transcript(
                snapshot.provider if snapshot is not None else "provider",
                f"{attempt.workload} transcription",
            )
        _stage, persisted = self._transcript_artifacts.persist_stage_result(
            attempt.id,
            expected_version=attempt.state_version,
            transcript_text=transcript_text,
            units=units,
            evidence=evidence,
            lease_owner=owner,
        )
        return persisted

    async def _persist_provider_stage_before_local_diarization_async(
        self,
        **kwargs: Any,
    ) -> AttemptRecord:
        return await to_thread_cancellation_barrier(
            self._persist_provider_stage_before_local_diarization,
            **kwargs,
        )

    async def _source_asset_registration(
        self,
        rec: TranscriptRecord,
        path: Path,
        route: FrozenTranscriptionRoute,
        *,
        asset_kind: str,
    ) -> Callable[[DurableTranscriptionCheckpoint | None], Awaitable[str]]:
        """Bind the asset to the fresh checkpoint read of the job source.

        A failed setup still needs an asset for the two-phase source purge. Routes
        without a checkpoint keep their original, immediate registration.
        """
        asset_id: str | None = None

        async def register(checkpoint: DurableTranscriptionCheckpoint | None) -> str:
            nonlocal asset_id
            if asset_id is None:
                asset_id = ""  # Do not retry a failed registration during cleanup.
                asset_id = await self._register_transcript_source_asset(
                    rec, path, asset_kind=asset_kind, checkpoint=checkpoint
                )
            return asset_id

        if not self._file_checkpoint_job_id(rec, route):
            await register(None)
        return register

    @staticmethod
    async def _finish_pending_source_asset(
        register: Callable[[DurableTranscriptionCheckpoint | None], Awaitable[str]],
    ) -> None:
        """Preserve the original setup failure and allow normal source cleanup to run."""
        try:
            await register(None)
        except Exception as exc:
            _wa().logger.warning("Source asset registration during cleanup failed ({})", type(exc).__name__)

    async def _register_transcript_source_asset(
        self,
        rec: TranscriptRecord,
        path: Path,
        *,
        asset_kind: str,
        checkpoint: DurableTranscriptionCheckpoint | None = None,
    ) -> str:
        resolved = path.resolve()
        try:
            relative = resolved.relative_to(_wa().data_dir().resolve()).as_posix()
        except ValueError:
            return ""

        def register() -> str:
            for asset in self._transcript_artifacts.list_source_assets(rec.id):
                if asset.state != SourceAssetState.PURGED and asset.relative_path == relative:
                    return asset.id
            if checkpoint is None:
                hasher = hashlib.sha256()
                byte_count = 0
                with resolved.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        hasher.update(chunk)
                        byte_count += len(chunk)
                digest = hasher.hexdigest()
            else:
                if checkpoint.source_path != str(resolved) or checkpoint.job_id != self._job_ids_by_transcript.get(
                    rec.id
                ):
                    raise TranscriptPersistenceError("Transcription source changed before asset registration")
                digest, byte_count = checkpoint.source_digest, resolved.stat().st_size
            return self._transcript_artifacts.add_source_asset(
                transcript_id=rec.id,
                source_track="mix",
                asset_kind=asset_kind,
                purpose="processing_only",
                relative_path=relative,
                sha256=digest,
                byte_count=byte_count,
            ).id

        # The write lock can be held for a long time by another commit, so the
        # whole registration stays off the event loop.
        return await to_thread_cancellation_barrier(register)

    async def _release_source_directory(self, transcript_id: str, directory: Path, *, reason: str) -> None:
        """Purge one job source off the event loop, in crash-recoverable order.

        One worker owns all three steps. A canceled caller therefore never
        leaves the directory behind between the two durable asset states.
        """

        def release() -> None:
            if transcript_id:
                self._mark_source_assets_purge_pending(transcript_id)
            remove_tree(directory)
            if transcript_id:
                self._mark_source_assets_purged(transcript_id, reason=reason)

        await to_thread_cancellation_barrier(release)

    def _mark_source_assets_purge_pending(self, transcript_id: str) -> None:
        for asset in self._transcript_artifacts.list_source_assets(transcript_id):
            if asset.state == SourceAssetState.AVAILABLE:
                self._transcript_artifacts.mark_source_asset_purge_pending(
                    asset.id, expected_version=asset.state_version
                )

    def _mark_source_assets_purged(self, transcript_id: str, *, reason: str) -> None:
        for asset in self._transcript_artifacts.list_source_assets(transcript_id):
            if asset.state == SourceAssetState.PURGE_PENDING:
                self._transcript_artifacts.mark_source_asset_purged(
                    asset.id,
                    expected_version=asset.state_version,
                    tombstone_reason=reason,
                )

    @property
    def file_upload_root(self) -> Path:
        """Root owned by the File ingest domain before durable job hand-off."""

        return self._downloads_dir / "files"

    def plan_file_upload(self, *, source_is_video: bool) -> FileUploadPlan:
        """Select one provider route and every byte limit used by this upload."""

        provider = None
        try:
            provider = self._select_available_provider()
            _wa()._validate_provider_ready(provider)
        except RuntimeError as exc:
            # An explicit duplicate check can still read the original bytes
            # under the selected provider's raw limit (the default if none).
            limits = file_upload_limits(provider, source_is_video=source_is_video)
            raise FileProviderUnavailable(
                ingest=limits.ingest, missing_onnx_model=isinstance(exc, OnnxModelMissing)
            ) from exc
        route = self._freeze_background_provider_route(
            workload="file",
            provider=provider,
            language=_wa().Config.LANGUAGE or "auto",
        )
        _wa()._preload_scriber_pipeline_runtime()
        return FileUploadPlan(
            route=route,
            limits=file_upload_limits(provider, source_is_video=source_is_video),
        )

    async def _persisted_file_upload_plan(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
    ) -> FileUploadPlan | None:
        """Load exact admission evidence; return ``None`` only for legacy jobs."""

        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            # Focused internal callers that are not scheduled jobs retain the
            # legacy live-config path below.
            return None
        job = await asyncio.to_thread(self._job_store.get, job_id)
        if job is None:
            raise TranscriptPersistenceError("File job is missing its durable upload plan")
        evidence = job.payload.get("fileUploadPlan")
        if evidence is None:
            # Jobs persisted before schema v1 remain resumable.
            return None
        try:
            return FileUploadPlan.from_durable_evidence(
                route=route,
                evidence=evidence,
            )
        except ValueError as exc:
            raise TranscriptPersistenceError("File job has invalid durable upload plan evidence") from exc

    async def start_file_transcription(
        self,
        file_path: Path,
        original_filename: str,
        *,
        plan: FileUploadPlan,
        transcript_id: str | None = None,
        import_source: ImportSource | None = None,
    ) -> TranscriptRecord:
        """Adopt an upload and bind it atomically to one durable queued job.

        Ownership transfers at method entry. Before enqueue, every failure or
        cancellation removes a Scriber-owned upload. Once enqueue commits, the
        queued job keeps the source and is published/scheduled before this
        method can deliver cancellation back to its caller.
        """
        rec: TranscriptRecord | None = None
        history_published = False
        job_scheduled = False
        failure_reconciled = False
        podcast = bool(transcript_id and file_path.parent == self.file_upload_root / f"podcast-{transcript_id}")
        parent_owned = False

        def adopt_durable_job() -> None:
            """Make the in-process projection match an already committed job."""

            nonlocal history_published, job_scheduled
            if rec is None:
                return
            if not history_published:
                self._add_to_history(rec)
                history_published = True
            if job_scheduled:
                return
            try:
                self._schedule_file_job(rec, file_path)
                job_scheduled = True
            except Exception:
                # The durable queue and source remain authoritative. A normal
                # retry scan or the next process startup can reconcile them.
                if rec.id in self._running_tasks:
                    job_scheduled = True
                    return
                _wa().logger.exception(
                    "Failed to schedule durable file job {}; queued source retained",
                    rec.id,
                )
                try:
                    self._schedule_retry_scan(0.0)
                except Exception:
                    _wa().logger.exception(
                        "Failed to request reconciliation for durable file job {}",
                        rec.id,
                    )

        async def release_unenqueued_source() -> None:
            await self._cleanup_owned_file_source(file_path, reason="enqueue_failed")
            if rec is not None and parent_owned:
                await self._rollback_unqueued_parent(rec)

        try:
            if not file_path.exists():
                raise ValueError("Uploaded file not found")

            title = original_filename or file_path.name
            duration_seconds, pending_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(_wa()._probe_media_duration_seconds, file_path)
            )
            if pending_cancel is not None:
                raise pending_cancel
            duration_label = _wa()._format_duration(duration_seconds) if duration_seconds is not None else "--:--"
            # Get file size for display
            try:
                file_size_bytes = file_path.stat().st_size
                if file_size_bytes >= 1_000_000_000:
                    file_size = f"{file_size_bytes / 1_000_000_000:.1f}GB"
                elif file_size_bytes >= 1_000_000:
                    file_size = f"{file_size_bytes / 1_000_000:.1f}MB"
                elif file_size_bytes >= 1_000:
                    file_size = f"{file_size_bytes / 1_000:.1f}KB"
                else:
                    file_size = f"{file_size_bytes}B"
            except Exception:
                file_size = ""

            started_at = _wa().datetime.now()
            rec = TranscriptRecord(
                id=transcript_id or uuid4().hex,
                title=title,
                date=_wa()._format_date_label(started_at),
                duration=duration_label,
                status="processing",
                type="file",
                language=plan.route.language,
                step="Queued",
                source_url=str(file_path),
                processing_started_at=started_at.isoformat(),
            )
            # Store file size in content temporarily for display
            if file_size:
                rec.channel = file_size  # Reuse channel field for file size display

            async with self._resume_jobs_lock, self._background_admission_guard(rec.id) as reserved:
                if not reserved:
                    # The other owner may be using this very upload.
                    failure_reconciled = True
                    raise TranscriptPersistenceError("Could not reserve file admission")
                parent_owned = not podcast
                try:
                    if podcast and self.transcript_was_deleted(rec.id, include_pending=True):
                        raise TranscriptPersistenceError("The podcast transcript is unavailable")
                    _, pending_cancel = await await_with_delayed_cancellation(
                        self._ensure_artifact_transcript_row(rec, import_source=import_source, create_only=True)
                        if podcast
                        else self._ensure_artifact_transcript_row(rec, import_source=import_source)
                    )
                    parent_owned = True
                    if pending_cancel is not None:
                        raise pending_cancel
                    if podcast and self.transcript_was_deleted(rec.id, include_pending=True):
                        raise TranscriptPersistenceError("The podcast transcript is unavailable")

                    await self._enqueue_background_job_async(
                        rec,
                        job_type=JobType.FILE,
                        payload={
                            "path": str(file_path),
                            "title": rec.title,
                            "language": rec.language,
                            "originalFilename": original_filename,
                            "executionRoute": self._job_execution_route(plan.route),
                            "fileUploadPlan": plan.durable_evidence(),
                        },
                    )
                    uncertain_job_id = self._uncertain_job_commits.get(rec.id)
                    if uncertain_job_id == self._job_ids_by_transcript.get(rec.id):
                        self._add_to_history(rec)
                        history_published = True
                        try:
                            self._schedule_retry_scan(0.0)
                        except Exception:
                            _wa().logger.exception(
                                "Failed to request reconciliation for uncertain file job {}",
                                rec.id,
                            )
                        try:
                            await self._broadcast_history_updated(
                                record=rec,
                                reason="job_admission_pending",
                            )
                        except Exception:
                            _wa().logger.exception(
                                "Failed to broadcast pending file job admission {}",
                                rec.id,
                            )
                        return rec

                    adopt_durable_job()
                    self._emit_workflow_event(
                        message="File job queued",
                        event="api.job.created",
                        workflow="file",
                        stage="job_created",
                        record=rec,
                        milestone=True,
                        outcome="queued",
                    )
                    await self._broadcast_history_updated(record=rec, reason="job_created")
                    return rec
                except BaseException:
                    if not parent_owned:
                        # A colliding ID may already have a durable job. We
                        # own only our upload, never that job or its parent.
                        failure_reconciled = True
                        await _wa()._await_cleanup_barrier(release_unenqueued_source())
                        raise
                    uncertain_job_id = self._uncertain_job_commits.get(rec.id)
                    commit_uncertain = bool(
                        uncertain_job_id and uncertain_job_id == self._job_ids_by_transcript.get(rec.id)
                    )
                    if commit_uncertain:
                        if not history_published:
                            self._add_to_history(rec)
                            history_published = True
                        try:
                            self._schedule_retry_scan(0.0)
                        except Exception:
                            _wa().logger.exception(
                                "Failed to request reconciliation for uncertain file job {}",
                                rec.id,
                            )
                    elif rec.id in self._job_ids_by_transcript:
                        adopt_durable_job()
                    else:
                        await _wa()._await_cleanup_barrier(release_unenqueued_source())
                    failure_reconciled = True
                    raise
        except BaseException:
            if not failure_reconciled:
                await _wa()._await_cleanup_barrier(release_unenqueued_source())
            raise

    async def _finalize_prepared_route(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
        prepared: PreparedProviderAudio,
    ) -> FrozenTranscriptionRoute:
        exact_route = self._freeze_background_provider_route(
            workload=route.workload,
            provider=route.provider,
            language=route.language,
            language_is_frozen=True,
            model=route.model,
            provider_route=route.provider_route,
            audio_input_format=prepared.selected_format.value,
            audio_selection_mode=prepared.selection_mode.value,
            audio_preparation_implementation=prepared.implementation,
            provider_region=route.provider_region,
            provider_endpoint_sha256=route.provider_endpoint_sha256,
        )
        exact_route = self._restore_response_contract(exact_route, self._job_execution_route(route))
        await self._finalize_job_execution_route(rec, exact_route, prepared)
        return exact_route

    @staticmethod
    def _provider_file_call(
        pipeline: Any,
        provider: str,
        path: Path,
        prepared: PreparedProviderAudio | None,
    ) -> Awaitable[Any]:
        if not _wa().supports_direct_file_upload(provider):
            return pipeline.transcribe_file(str(path))
        if prepared is None:
            return pipeline.transcribe_file_direct(str(path))
        return pipeline.transcribe_file_direct(str(path), prepared_audio=prepared)

    async def _check_provider_request_failure(
        self,
        rec: TranscriptRecord,
        provider: str,
        pipeline: Any,
        fence_persisted: bool,
        error: Exception,
    ) -> None:
        # A previous attempt can still own an in-flight part even when the
        # current worker has not sent any data.
        if isinstance(error, TranscriptionPartOutcomeUnknown):
            return
        if not getattr(pipeline, "_provider_request_started", False):
            if fence_persisted:
                await self._mark_job_provider_request_safe_to_retry(rec, provider=provider)
            return
        # A complete rejection has a known cause. Keep its no-replay fence even
        # when the response cannot tell us whether the provider charged for it.
        if not (isinstance(error, ProviderTransportError) and error.status is not None and error.status >= 400):
            raise ProviderRequestAcceptanceUnknown(provider) from error

    @staticmethod
    def _provider_transcript(
        rec: TranscriptRecord,
        provider: str,
        pipeline: Any,
        duration_seconds: float,
    ) -> _ProviderTranscript:
        text = rec.content_text()
        units, evidence = stage_units_from_provider(
            provider=provider,
            payload=getattr(pipeline, "last_structured_transcript_payload", None),
            text=text,
            duration_ms=(
                max(1, round(duration_seconds * 1_000))
                if duration_seconds > 0.0
                else duration_label_to_ms(rec.duration, fallback_ms=0)
            ),
        )
        return _ProviderTranscript(transcript_text=text, units=units, evidence=evidence)

    async def _commit_media_stage(
        self,
        rec: TranscriptRecord,
        stage: _ProviderTranscript,
        *,
        attempt: AttemptRecord,
        owner: str,
        provider: str,
        pipeline: Any,
        audio_path: Path,
        source_asset_id: str,
    ) -> str:
        """Publish the durable provider result before attempting local speaker detection."""
        await self._mark_job_provider_result_durable(rec, provider=provider, attempt_id=attempt.id)
        mark_result_durable = getattr(pipeline, "mark_provider_result_durable", None)
        if callable(mark_result_durable):
            mark_result_durable()
        local_segments = await self._apply_speaker_diarization_fallback(
            rec,
            provider=provider,
            pipeline=pipeline,
            audio_path=audio_path,
        )
        self._publish_media_progress(rec, "finalizing")
        if local_segments:
            units = stage_units_from_local_segments(local_segments)
            stage = {
                **stage,
                "units": units,
                "evidence": {
                    **stage["evidence"],
                    "localDiarizationApplied": True,
                    "localSpeakerIntervals": len(units),
                },
            }
        return await self._commit_transcript_artifact_async(
            rec,
            attempt=attempt,
            owner=owner,
            source_asset_id=source_asset_id,
            **stage,
        )

    async def _transcribe_file_to_canonical_artifact(
        self,
        rec: TranscriptRecord,
        file_path: Path,
        *,
        provider: str,
        frozen_route: FrozenTranscriptionRoute | None = None,
    ) -> str:
        route = frozen_route or self._freeze_background_provider_route(
            workload="file",
            provider=provider,
            language=rec.language,
        )
        recovered_content = await self._recover_bound_provider_result(rec, route)
        if recovered_content is not None:
            return recovered_content
        # A resumed job has no upload that already started this.
        _wa()._preload_scriber_pipeline_runtime()
        if frozen_route is not None and _wa().supports_direct_file_upload(provider):
            if not route.provider_audio_capability_id:
                raise ValueError("The frozen provider/model route has no verified batch audio capability.")
            upload_plan = await self._persisted_file_upload_plan(rec, route)
            final_audio_max_bytes = (
                upload_plan.final_audio_max_bytes
                if upload_plan is not None
                else file_upload_limits(provider, source_is_video=False).final_audio.max_bytes
            )
            async with _wa().prepare_provider_audio_file(
                file_path,
                provider=route.provider,
                model=route.model,
                max_bytes=final_audio_max_bytes,
            ) as prepared:
                exact_route = await self._finalize_prepared_route(rec, route, prepared)
                return await self._transcribe_file_route_to_canonical_artifact(
                    rec,
                    file_path,
                    provider=provider,
                    provider_file_path=prepared.path,
                    route=exact_route,
                    prepared_audio=prepared,
                )

        return await self._transcribe_file_route_to_canonical_artifact(
            rec,
            file_path,
            provider=provider,
            provider_file_path=file_path,
            route=route,
            prepared_audio=None,
        )

    async def _transcribe_file_route_to_canonical_artifact(
        self,
        rec: TranscriptRecord,
        file_path: Path,
        *,
        provider: str,
        provider_file_path: Path,
        route: FrozenTranscriptionRoute,
        prepared_audio: PreparedProviderAudio | None,
    ) -> str:
        await self._ensure_artifact_transcript_row(rec)
        probed_duration_seconds = await asyncio.to_thread(_wa()._probe_media_duration_seconds, file_path)
        duration_seconds = _wa()._resolved_media_duration_seconds(probed_duration_seconds, rec.duration)
        if duration_seconds > 0.0:
            rec.duration = _wa()._format_duration(duration_seconds)
        _wa()._validate_provider_media_duration(
            provider=provider,
            model=route.model,
            duration_seconds=duration_seconds,
            workflow_label="file",
        )
        register_source = await self._source_asset_registration(rec, file_path, route, asset_kind="uploaded_audio")
        try:
            attempt, owner, recovery = await self._begin_transcript_artifact_async(rec, route)
        except Exception, asyncio.CancelledError:
            await self._finish_pending_source_asset(register_source)
            raise
        if recovery is not None:
            source_asset_id = await register_source(None)
            self._publish_media_progress(rec, "finalizing")
            content = await self._commit_transcript_artifact_async(
                rec,
                attempt=attempt,
                owner=owner,
                transcript_text=recovery.stage_result.transcript_text,
                units=recovery.stage_result.units,
                evidence=recovery.stage_result.evidence,
                source_asset_id=source_asset_id,
            )
            if rec.id in self._job_ids_by_transcript:
                await self._record_job_executed_route(rec, route)
            return content
        lease_guard_stop, lease_guard_task = self._start_transcript_artifact_lease_guard(
            attempt=attempt,
            owner=owner,
        )

        def on_transcription(text: str, is_final: bool) -> None:
            if not is_final:
                return
            rec.append_final_text(text)

        pipeline: Any | None = None
        provider_request_fence_persisted = False
        provider_started = _wa().time.monotonic()
        try:
            on_progress, on_part_progress = self._media_provider_callbacks(rec, route, duration_seconds, attempt)
            pipeline = await _wa()._create_scriber_pipeline_off_loop(
                service_name=provider,
                on_status_change=None,
                on_audio_level=None,
                on_transcription=on_transcription,
                on_progress=on_progress,
                on_part_progress=on_part_progress,
                enable_speaker_diarization=True,
                execution_route=route.execution_route(),
                direct_file_expected_duration_seconds=duration_seconds,
                provider_http_transport=getattr(self, "_provider_http_transport", None),
            )
            transcribe_timeout = self._pipeline_transcription_timeout_seconds(
                pipeline,
                env_key="SCRIBER_TIMEOUT_FILE_TRANSCRIBE_SEC",
            )
            pipeline.transcription_checkpoint = await self._file_transcription_checkpoint(
                rec, file_path, route, register_source=register_source
            )
            provider_request_fence_persisted = await self._mark_job_provider_request_may_be_committed(
                rec,
                provider=provider,
            )
            provider_call = self._provider_file_call(pipeline, provider, provider_file_path, prepared_audio)
            provider_started = _wa().time.monotonic()
            self._emit_workflow_event(
                message="File provider request started",
                event="file.provider.started",
                workflow="file",
                stage="provider",
                record=rec,
                provider=provider,
                outcome="started",
            )
            with _wa().logger.contextualize(
                trace_id=self._trace_id_for(rec.id),
                transcript_id=rec.id,
                job_id=self._job_ids_by_transcript.get(rec.id),
                workflow="file",
                provider=provider,
            ):
                await self._await_with_timeout(
                    provider_call,
                    timeout_seconds=transcribe_timeout,
                    timeout_label="File transcription",
                )
            self._publish_media_progress(rec, "finalizing")
            self._emit_workflow_event(
                message="File provider response received",
                event="file.provider.completed",
                workflow="file",
                stage="provider",
                record=rec,
                provider=provider,
                outcome="success",
                duration_ms=(_wa().time.monotonic() - provider_started) * 1000,
            )
        except asyncio.CancelledError:
            self._emit_workflow_event(
                message="File provider stage canceled",
                event="file.provider.canceled",
                workflow="file",
                stage="provider",
                record=rec,
                provider=provider,
                outcome="cancelled",
                duration_ms=(_wa().time.monotonic() - provider_started) * 1000,
            )
            await self._stop_transcript_artifact_lease_guard(
                lease_guard_stop,
                lease_guard_task,
            )
            await self._terminate_artifact_attempt_before_result_async(attempt, owner=owner, canceled=True)
            raise
        except Exception as exc:
            self._emit_workflow_event(
                message="File provider stage failed",
                event="file.provider.failed",
                workflow="file",
                stage="provider",
                record=rec,
                provider=provider,
                outcome="failure",
                level="WARNING",
                duration_ms=(_wa().time.monotonic() - provider_started) * 1000,
                meta={
                    "error_type": type(exc).__name__,
                    **(exc.diagnostic_metadata() if isinstance(exc, ProviderTransportError) else {}),
                },
            )
            await self._stop_transcript_artifact_lease_guard(
                lease_guard_stop,
                lease_guard_task,
            )
            await self._terminate_artifact_attempt_before_result_async(attempt, owner=owner, canceled=False)
            await self._check_provider_request_failure(rec, provider, pipeline, provider_request_fence_persisted, exc)
            raise
        finally:
            await self._finish_pending_source_asset(register_source)

        try:
            stage = self._provider_transcript(rec, provider, pipeline, duration_seconds)
            attempt = await self._persist_provider_stage_before_local_diarization_async(
                attempt=attempt,
                owner=owner,
                **stage,
            )
            content = await self._commit_media_stage(
                rec,
                stage,
                attempt=attempt,
                owner=owner,
                provider=provider,
                pipeline=pipeline,
                audio_path=file_path,
                source_asset_id=await register_source(None),
            )
            if rec.id in self._job_ids_by_transcript:
                await self._record_job_executed_route(rec, route, prepared=prepared_audio)
            return content
        except asyncio.CancelledError:
            await self._stop_transcript_artifact_lease_guard(
                lease_guard_stop,
                lease_guard_task,
            )
            await self._terminate_artifact_attempt_before_result_async(
                attempt,
                owner=owner,
                canceled=True,
            )
            raise
        except Exception as exc:
            await self._stop_transcript_artifact_lease_guard(
                lease_guard_stop,
                lease_guard_task,
            )
            await self._terminate_artifact_attempt_before_result_async(
                attempt,
                owner=owner,
                canceled=False,
            )
            retry_error = _wa()._retry_error_after_provider_result(
                provider,
                exc,
                provider_result_received=True,
                provider_result_attempt_id=attempt.id,
            )
            raise retry_error from exc
        finally:
            await self._stop_transcript_artifact_lease_guard(
                lease_guard_stop,
                lease_guard_task,
            )

    async def _complete_media_content(
        self,
        rec: TranscriptRecord,
        *,
        workflow: str,
        provider: str,
        content: str,
        started_at: float,
        source: str = "",
    ) -> None:
        """Commit the transcript before a summary can start or a client can request one."""
        label = "YouTube" if workflow == "youtube" else "File"
        if not content.strip():
            _wa()._raise_empty_transcript(
                provider, "YouTube transcription" if workflow == "youtube" else "file transcription"
            )
        _wa().logger.info("{} {} completed: {} chars", label, source or "transcription", len(content))
        rec.status = "completed"
        rec.step = "Completed"
        rec.updated_at = _wa().datetime.now().isoformat()
        owner = self._claim_auto_summary_task(rec, content)
        try:
            await self._save_transcript_to_db_async(rec, require_success=True, terminal_parent_transition=True)
            await self._broadcast_history_updated(record=rec, reason="transcript_completed")
            captions = source == "captions"
            self._emit_workflow_event(
                message="YouTube captions loaded" if captions else f"{label} transcription completed",
                event="youtube.captions.completed" if captions else "pipeline.transcription.completed",
                workflow=workflow,
                stage="transcript_done",
                component="youtube_captions" if captions else "pipeline",
                record=rec,
                provider=provider,
                milestone=True,
                duration_ms=(_wa().time.monotonic() - started_at) * 1000,
                outcome="success",
                meta={"chars": len(content), **({"source": source} if source else {})},
            )
            if owner is not None:
                await self._auto_summarize_record(rec, content, workflow=workflow, provider=provider)
        finally:
            if owner is not None:
                self._unregister_summary_task(rec.id, owner)

    async def _auto_summarize_record(
        self, rec: TranscriptRecord, content: str, *, workflow: str, provider: str
    ) -> None:
        """A summary failure or cancellation must leave the completed transcript usable."""
        # A replayed completion is not permission to retry a previous attempt.
        if rec.summary_status != "idle" or rec.summary.strip():
            return
        owner = asyncio.current_task()
        initial_cancellations = owner.cancelling() if owner else 0
        pending_revision: str | None = None

        def canceled() -> bool:
            return self.transcript_was_deleted(rec.id, include_pending=True) or (
                owner is not None and owner.cancelling() > initial_cancellations
            )

        def owns_pending() -> bool:
            # A cache refresh during generation cannot transfer a newer
            # attempt's permission to this provider result.
            return rec.summary_status == "pending" and (
                pending_revision is None or rec.summary_updated_at == pending_revision
            )

        try:
            from src.summarization import summarize_text, summary_preview

            if not await self._persist_auto_summary(rec):
                return
            pending_revision = rec.summary_updated_at
            if canceled():
                raise asyncio.CancelledError
            started = _wa().time.monotonic()
            model = _wa().Config.SUMMARIZATION_MODEL
            self._emit_workflow_event(
                message=f"Summary generation started ({model})",
                event="summary.generation.started",
                workflow=workflow,
                stage="summarizing",
                component="summarization",
                record=rec,
                provider=provider,
                milestone=True,
                outcome="started",
            )
            publish: Callable[[str], None] | None = self._summary_preview_publisher(rec.id)

            def preview(text: str) -> None:
                if publish is not None and not canceled():
                    publish(text)

            try:
                with summary_preview(preview):
                    summary = await summarize_text(content, model, duration=rec.duration)
            finally:
                # Provider tasks can retain a copy of the streaming context.
                publish = None
                if self._summary_tasks.get(rec.id) is owner:
                    self._discard_summary_preview(rec.id)
            if canceled():
                raise asyncio.CancelledError
            if not owns_pending():
                return
            if not summary or not summary.strip():
                raise RuntimeError("The provider returned an empty summary.")
            if not await self._persist_auto_summary(rec, summary=summary):
                return
            _wa().logger.info("{} auto-summarization completed: {} chars", workflow, len(rec.summary))
            self._emit_workflow_event(
                message="Summary generation completed",
                event="summary.generation.completed",
                workflow=workflow,
                stage="summary_done",
                component="summarization",
                record=rec,
                provider=provider,
                milestone=True,
                duration_ms=(_wa().time.monotonic() - started) * 1000,
                outcome="success",
                meta={"chars": len(rec.summary)},
            )
        except asyncio.CancelledError:
            _wa().logger.info("{} auto-summarization canceled after transcription completed", workflow)
            if owns_pending():
                await self._persist_auto_summary(rec, error="Summary canceled", canceled=True)
        except Exception as exc:
            _wa().logger.warning("Auto-summarization failed (error_type={})", type(exc).__name__)
            if owns_pending():
                await self._persist_auto_summary(rec, error=exc)
            self._emit_workflow_event(
                message="Summary generation failed",
                event="summary.generation.failed",
                workflow=workflow,
                stage="summarizing",
                level="WARNING",
                component="summarization",
                record=rec,
                provider=provider,
                outcome="failure",
                error_category=classify_error_message(str(exc)).value,
                meta={"error_type": type(exc).__name__},
            )

    async def _fail_media_transcription(
        self,
        rec: TranscriptRecord,
        exc: Exception,
        *,
        workflow: str,
        provider: str,
        provider_phase: bool,
        provider_result_received: bool,
        provider_result_attempt_id: str = "",
    ) -> None:
        """Decide on a safe retry once, before projecting a terminal failure."""
        youtube = workflow == "youtube"
        label = "YouTube" if youtube else "File"
        download = youtube and isinstance(exc, YouTubeDownloadError)
        storage = isinstance(exc, TranscriptPersistenceError)
        if provider_phase and not (storage or download):
            self._record_provider_failure(provider, exc)
        retry_error = _wa()._retry_error_after_provider_result(
            provider,
            exc,
            provider_result_received=provider_result_received,
            provider_result_attempt_id=provider_result_attempt_id,
        )
        if await self._schedule_retry_if_allowed(rec, retry_error):
            return

        meta = exception_diagnostics(exc)
        category = classify_error_message(str(exc))
        message = f"{label} transcription failed"
        if storage:
            detail = "Failed to save transcript."
            message = f"{label} transcript persistence failed"
            category = ErrorCategory.INTERNAL_BUG
        elif download:
            detail = exc.public_message()
            message = "YouTube download failed"
        elif isinstance(exc, TimeoutError):
            subject = "YouTube download" if youtube and not provider_phase else f"{label} transcription"
            detail = f"{subject} timed out."
            message = f"{label} transcription timed out"
        elif isinstance(exc, (ProviderRequestAcceptanceUnknown, TranscriptionPartOutcomeUnknown)):
            detail = "The provider request outcome is unknown. Automatic replay was disabled."
        elif isinstance(exc, _TranscriptionValidationError):
            detail = str(exc)
            category = ErrorCategory.AUDIO_INVALID
        elif isinstance(exc, OSError) and (exc.errno == 28 or getattr(exc, "winerror", None) == 112):
            detail = "Not enough disk space."
        elif str(exc) in (
            "Uploaded file not found",
            "The original transcription source is no longer available",
            "The frozen provider/model route has no verified batch audio capability.",
        ):
            detail = str(exc)
        else:
            public_error = self._provider_user_error(exc, provider=provider)
            detail = public_error.message
            category = public_error.category
            if isinstance(exc, ProviderTransportError):
                meta.update(exc.diagnostic_metadata())

        rec.fail_media(detail, step="Failed to save transcript" if storage else "Failed")

        self._emit_workflow_event(
            message=message,
            event="youtube.download.failed" if download else "api.job.failed",
            workflow=workflow,
            stage="downloading" if download else "job_failed",
            level="ERROR",
            component="youtube_download" if download else "web_api",
            record=rec,
            provider=provider,
            milestone=True,
            outcome="timeout" if isinstance(exc, TimeoutError) else "failure",
            error_category=category.value,
            meta=meta,
        )

    async def _finish_media_job(
        self, rec: TranscriptRecord, *, workflow: str, provider: str, started_at: float
    ) -> None:
        if rec._job_claim_lost:
            return
        if rec.status == "completed":
            self._emit_workflow_event(
                message="YouTube job completed" if workflow == "youtube" else "File job completed",
                event="api.job.completed",
                workflow=workflow,
                stage="job_done",
                record=rec,
                provider=provider,
                milestone=True,
                duration_ms=(_wa().time.monotonic() - started_at) * 1000,
                outcome="success",
            )
        rec.updated_at = _wa().datetime.now().isoformat()
        if rec.status != "completed" and not rec._persistence_failed:
            await self._save_transcript_to_db_async(rec, terminal_parent_transition=rec.status in {"failed", "stopped"})
            if rec._job_claim_lost:
                return
        reason = "job_done"
        if rec.status == "processing":
            sample = rec._media_progress.sample
            reason = "retry_scheduled" if sample and sample.phase == "retrying" else "progress"
        await self._broadcast_history_updated(record=rec, reason=reason)

    async def _run_file_transcription(
        self,
        rec: TranscriptRecord,
        file_path: Path,
        *,
        provider: str,
        frozen_route: FrozenTranscriptionRoute | None = None,
    ) -> None:
        """Run transcription on an uploaded file."""
        if frozen_route is None:
            frozen_route = self._scheduled_frozen_routes.get(rec.id)
        workflow_started = _wa().time.monotonic()
        provider_result_durable = False
        rec.step = "Preparing audio..."
        rec.updated_at = _wa().datetime.now().isoformat()
        self._publish_media_progress(rec, "preparing")
        await self._broadcast_history_updated(record=rec, reason="progress")
        self._emit_workflow_event(
            message="File transcription started",
            event="pipeline.transcription.started",
            workflow="file",
            stage="transcribing",
            component="pipeline",
            record=rec,
            provider=provider,
            milestone=True,
            outcome="started",
        )
        try:
            transcribe_started = _wa().time.monotonic()
            if frozen_route is None:
                content = await self._transcribe_file_to_canonical_artifact(rec, file_path, provider=provider)
            else:
                content = await self._transcribe_file_to_canonical_artifact(
                    rec,
                    file_path,
                    provider=provider,
                    frozen_route=frozen_route,
                )
            provider_result_durable = True
            await self._complete_media_content(
                rec, workflow="file", content=content, provider=provider, started_at=transcribe_started
            )
        except Exception as exc:
            await self._fail_media_transcription(
                rec,
                exc,
                workflow="file",
                provider=provider,
                provider_phase=True,
                provider_result_received=provider_result_durable,
            )
        finally:
            if rec.status != "processing" and rec.duration.strip() in {"", "--", "--:--", "-:--"}:
                rec.duration = _wa()._format_duration(_wa().time.monotonic() - workflow_started)
            await self._finish_media_job(rec, workflow="file", provider=provider, started_at=workflow_started)
