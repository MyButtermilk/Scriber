"""Canonical meeting transcript and analysis orchestration."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
import shutil
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from src import cohere_model as cohere, database
from src.audio_prepare import audio_preparation_implementation
from src.config import Config
from src.core.provider_audio_formats import (
    AudioInputFormat,
    AudioSelectionMode,
    ProviderAudioRouteKind,
    require_exact_audio_input_format,
    resolve_batch_provider_audio_capabilities,
    select_audio_input_format,
)
from src.core.provider_capabilities import (
    meeting_max_duration_seconds,
    supports_direct_file_upload,
)
from src.data.meeting_store import MeetingStore
from src.data.transcript_artifact_store import (
    ArtifactInputDraft,
    AttemptRecord,
    AttemptState,
    CanonicalSegment,
    RecoveryBundle,
    StageUnit,
    TrackRecoveryBundle,
    TrackStageResult,
    TranscriptArtifactStore,
)
from src.meeting_analysis import MEETING_ANALYSIS_SCHEMA_VERSION, analyze_meeting
from src.meeting_audio_retention import (
    compact_ready_meeting_audio,
    frozen_meeting_model,
    full_reprocess_metadata,
    retained_mix_path,
    retained_mix_source,
)
from src.meeting_finalizer_audio import PreparedMeetingTrack, _MeetingFinalizerAudioMixin
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.media_tools import require_media_tool as require_media_tool
from src.runtime.subprocess_utils import (
    communicate_or_kill_on_cancel as communicate_or_kill_on_cancel,
    hidden_subprocess_kwargs as hidden_subprocess_kwargs,
    read_stream_limited as read_stream_limited,
)
from src.speaker_diarization import DiarizationIneligibleError, diarization_component_installed
from src.speaker_enrollment import voice_reference_wav_from_file
from src.transcript_artifacts import (
    canonical_drafts,
    freeze_provider_route,
    stage_units_from_local_segments,
    stage_units_from_provider,
)

ProgressCallback = Callable[[str, float], Awaitable[None]]


_DERIVATIVE_TRANSPORTS = frozenset({"webm_opus_task_derivative", "mp3_task_derivative"})
_ATTEMPT_LEASE_TTL_SECONDS = 1_800.0
_ATTEMPT_LEASE_HEARTBEAT_SECONDS = 300.0
_ATTEMPT_LEASE_RETRY_DELAYS_SECONDS = (0.0, 0.5, 2.0)


class MeetingPlaybackError(RuntimeError):
    """The transcript is durable, but its playback mix could not be completed."""


class MeetingFinalizer(_MeetingFinalizerAudioMixin):
    def __init__(
        self,
        store: MeetingStore,
        audio_root: Path,
        pipeline_factory: Callable[..., Any],
        text_generator: Callable[..., Awaitable[str]],
        speaker_model: Any | None = None,
        speaker_diarizer: Any | None = None,
        artifact_store: TranscriptArtifactStore | None = None,
        provider_http_transport: Any | None = None,
    ) -> None:
        self.store = store
        self.audio_root = audio_root
        self.pipeline_factory = pipeline_factory
        self.text_generator = text_generator
        self.speaker_model = speaker_model
        self.speaker_diarizer = speaker_diarizer
        self.provider_http_transport = provider_http_transport
        self.artifact_store = artifact_store or TranscriptArtifactStore(Path(database._DB_PATH))
        self._active_attempt_lease: tuple[str, str] | None = None
        self._attempt_lease_heartbeat_task: asyncio.Task[None] | None = None
        self._playback_mix_task: asyncio.Task[Any] | None = None
        self._provider_derivative_tasks: dict[str, asyncio.Task[Path]] = {}
        self._delayed_cancel: asyncio.CancelledError | None = None

    @staticmethod
    def cleanup_stale_voice_reprocess_temp(audio_root: Path) -> int:
        """Remove crash-leftover decoded voice snippets before Meeting work starts."""

        root = (Path(audio_root) / ".runtime" / "voice-reprocess").resolve()
        try:
            root.relative_to(Path(audio_root).resolve())
        except ValueError:
            return 0
        removed = sum(1 for item in root.iterdir()) if root.is_dir() else 0
        shutil.rmtree(root, ignore_errors=True)
        return removed

    def _new_voice_reprocess_temp_dir(self) -> Path:
        audio_root = self.audio_root.resolve()
        root = (audio_root / ".runtime" / "voice-reprocess").resolve()
        try:
            root.relative_to(audio_root)
        except ValueError as exc:
            raise ValueError("Meeting voice-processing temp directory escaped the audio workspace.") from exc
        root.mkdir(parents=True, exist_ok=True)
        temporary = root / uuid4().hex
        temporary.mkdir(parents=False, exist_ok=False)
        return temporary

    @staticmethod
    def _ensure_transcript_parent(meeting: dict[str, Any]) -> None:
        if database.transcript_exists_or_raise(str(meeting["id"])):
            return
        created_at = str(meeting.get("createdAt") or meeting.get("startedAt") or "")
        database.save_transcript(
            {
                "id": meeting["id"],
                "title": meeting["title"],
                "date": created_at,
                "duration": "00:00",
                "status": "processing",
                "type": "meeting",
                "language": meeting.get("language", "auto"),
                "step": "Finalizing",
                "sourceUrl": "",
                "channel": "Meeting",
                "thumbnailUrl": "",
                "content": "",
                "createdAt": created_at,
                "updatedAt": created_at,
            }
        )

    def _frozen_meeting_route(self, meeting: dict[str, Any]):
        status = self.speaker_diarizer.status() if self.speaker_diarizer is not None else {}
        provider = str(meeting["finalProvider"])
        route_args: dict[str, Any] = {
            "workload": "meeting",
            "provider": provider,
            "source_track": "meeting_tracks",
            "language": str(meeting.get("language") or "auto"),
            "diarization_requested": True,
            "local_worker_manifest": {
                "enabled": self.speaker_diarizer is not None,
                "engine": "sherpa-onnx",
                "componentPresent": bool(status.get("installed")),
                "workerVersion": str(status.get("workerVersion") or "unknown"),
            },
            "transport": (
                "webm_opus_task_derivative"
                if provider.strip().lower() in {"soniox", "soniox_async"}
                else ("mp3_task_derivative" if provider.strip().lower() in {"modulate", "modulate_async"} else None)
            ),
            "model": frozen_meeting_model(meeting) or None,
        }
        base_route = freeze_provider_route(**route_args)
        if not supports_direct_file_upload(provider):
            return base_route

        capability = resolve_batch_provider_audio_capabilities(
            base_route.provider,
            base_route.model,
        )
        if base_route.transport == "webm_opus_task_derivative":
            selected_format = require_exact_audio_input_format(
                capability,
                AudioInputFormat.WEBM_OPUS,
                route_kind=ProviderAudioRouteKind.BATCH,
            )
            selection_mode = AudioSelectionMode.GENERATED
            implementation = "ffmpeg_webm_opus_control"
        elif base_route.transport == "mp3_task_derivative":
            selected_format = require_exact_audio_input_format(
                capability,
                AudioInputFormat.MP3,
                route_kind=ProviderAudioRouteKind.BATCH,
            )
            selection_mode = AudioSelectionMode.GENERATED
            implementation = "current_ffmpeg_mp3_fallback"
        else:
            # Canonical Meeting tracks are verified FLAC working files before
            # the artifact attempt begins. Freeze either exact pass-through or
            # the one generated representation before any provider request.
            selection = select_audio_input_format(
                capability,
                route_kind=ProviderAudioRouteKind.BATCH,
                original_format=AudioInputFormat.FLAC,
            )
            selected_format = selection.audio_format
            selection_mode = selection.mode
            implementation = audio_preparation_implementation(selection)

        return freeze_provider_route(
            **route_args,
            provider_route=base_route.provider_route,
            audio_input_format=selected_format,
            audio_selection_mode=selection_mode,
            audio_preparation_implementation=implementation,
        )

    @staticmethod
    def _track_audio_evidence(track: PreparedMeetingTrack) -> dict[str, Any]:
        return {
            "pcmSha256": track.pcm_sha256,
            "sampleCount": track.sample_count,
            "durationMs": track.duration_ms,
            "timelineOriginMs": track.timeline_origin_ms,
            **({"playbackMixSha256": track.playback_mix_sha256} if track.playback_mix_sha256 else {}),
        }

    @classmethod
    def _track_result_matches_audio(cls, track_result: Any, track: PreparedMeetingTrack) -> bool:
        evidence = getattr(track_result, "evidence", {})
        actual = evidence.get("sourceAudio") if isinstance(evidence, dict) else None
        return actual == cls._track_audio_evidence(track)

    def _first_upload_transport(self, meeting: dict[str, Any]) -> str | None:
        """Return the upload encoding every track needs, unless earlier results may replace a request."""
        meeting_id = str(meeting["id"])
        try:
            if not supports_direct_file_upload(str(meeting["finalProvider"])):
                return None
            transport = self._frozen_meeting_route(meeting).transport
            if (
                transport not in _DERIVATIVE_TRANSPORTS
                or self.artifact_store.get_head(meeting_id) is not None
                or self.artifact_store.latest_recoverable_for_transcript(meeting_id) is not None
                or self.artifact_store.latest_resumable_track_attempt(meeting_id) is not None
            ):
                return None
        except Exception as exc:
            # The attempt claim reports this error, after the recording is playable.
            logger.debug("Early Meeting upload encoding skipped ({})", type(exc).__name__)
            return None
        return transport

    def _begin_artifact_attempt(
        self, meeting: dict[str, Any]
    ) -> tuple[AttemptRecord, str, RecoveryBundle | TrackRecoveryBundle | None, dict[str, Any]]:
        owner = f"meeting-{uuid4().hex}"
        frozen_route = self._frozen_meeting_route(meeting)
        expected_route = frozen_route.snapshot_draft()
        recovered = self.artifact_store.latest_recoverable_for_transcript(meeting["id"])
        if (
            recovered is not None
            and self._route_snapshot_matches(recovered.route_snapshot, expected_route)
            and self._attempt_belongs_to_current_reprocess(meeting, recovered.attempt)
        ):
            bundle = self.artifact_store.claim_recovery_bundle(
                recovered.attempt.id,
                owner=owner,
                expected_version=recovered.attempt.state_version,
                ttl_seconds=_ATTEMPT_LEASE_TTL_SECONDS,
            )
            return bundle.attempt, owner, bundle, self._execution_route_for_snapshot(bundle.route_snapshot)

        partial = self.artifact_store.latest_resumable_track_attempt(meeting["id"])
        if (
            partial is not None
            and self._route_snapshot_matches(partial.route_snapshot, expected_route)
            and self._attempt_belongs_to_current_reprocess(meeting, partial.attempt)
        ):
            attempt = self.artifact_store.acquire_attempt_lease(
                partial.attempt.id,
                owner=owner,
                expected_version=partial.attempt.state_version,
                ttl_seconds=_ATTEMPT_LEASE_TTL_SECONDS,
            )
            return attempt, owner, partial, self._execution_route_for_snapshot(partial.route_snapshot)

        attempt = self.artifact_store.create_attempt(transcript_id=meeting["id"], workload="meeting")
        self.artifact_store.persist_route_snapshot(attempt.id, expected_route)
        attempt = self.artifact_store.acquire_attempt_lease(
            attempt.id,
            owner=owner,
            expected_version=attempt.state_version,
            ttl_seconds=_ATTEMPT_LEASE_TTL_SECONDS,
        )
        for expected, target in (
            (AttemptState.QUEUED, AttemptState.RESOLVING_SOURCE),
            (AttemptState.RESOLVING_SOURCE, AttemptState.SOURCE_READY),
            (AttemptState.SOURCE_READY, AttemptState.TRANSCRIBING),
        ):
            attempt = self.artifact_store.transition_attempt(
                attempt.id,
                expected_state=expected,
                expected_version=attempt.state_version,
                new_state=target,
                lease_owner=owner,
            )
        return attempt, owner, None, frozen_route.execution_route()

    @staticmethod
    def _route_snapshot_matches(actual: Any, expected: Any) -> bool:
        """Match only attempts frozen to the exact Meeting transcription route."""

        normalized_fields = (
            "workload",
            "source_track",
            "provider",
            "model",
            "transport",
            "language",
        )
        fields_match = all(
            str(getattr(actual, field, "") or "").strip().lower()
            == str(getattr(expected, field, "") or "").strip().lower()
            for field in normalized_fields
        )
        actual_options = getattr(actual, "request_options", {})
        expected_options = getattr(expected, "request_options", {})
        return bool(
            fields_match
            and isinstance(actual_options, dict | Mapping)
            and isinstance(expected_options, dict | Mapping)
            and dict(actual_options) == dict(expected_options)
        )

    @staticmethod
    def _attempt_belongs_to_current_reprocess(meeting: dict[str, Any], attempt: Any) -> bool:
        """Reject provider evidence that predates an explicit full reprocess.

        A failed attempt started by this reprocess remains recoverable on a
        later retry. Evidence left by an older provider cycle must never be
        attached to the new request merely because its provider name matches.
        """

        metadata = full_reprocess_metadata(meeting)
        if not metadata:
            return True
        requested_raw = str(metadata.get("reprocessRequestedAt") or "").strip()
        created_raw = str(getattr(attempt, "created_at", "") or "").strip()
        if not requested_raw or not created_raw:
            return False
        try:
            requested = datetime.fromisoformat(requested_raw.replace("Z", "+00:00"))
            created = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            if requested.tzinfo is None:
                requested = requested.replace(tzinfo=UTC)
            if created.tzinfo is None:
                created = created.replace(tzinfo=UTC)
            return created.astimezone(UTC) >= requested.astimezone(UTC)
        except ValueError:
            return False

    def _completed_artifact_for_current_finalization(
        self, meeting: dict[str, Any], tracks: dict[str, PreparedMeetingTrack]
    ) -> tuple[CanonicalSegment, ...] | None:
        """Return the exact committed artifact whose Meeting projection may lag.

        Canonical artifact publication and the Meeting projection intentionally
        live in separate SQLite ownership boundaries.  If the process exits
        between those durable commits, retrying must project the already-paid
        provider result instead of calling the provider again.  The explicit
        reprocess timestamp prevents an older canonical head from being reused
        for a newer user request.
        """

        head = self.artifact_store.get_head(str(meeting["id"]))
        if head is None:
            return None
        artifact = self.artifact_store.get_artifact(head.artifact_id)
        if artifact is None or artifact.transcript_id != str(meeting["id"]):
            return None
        attempt = self.artifact_store.get_attempt(artifact.attempt_id)
        route = self.artifact_store.get_route_snapshot(artifact.attempt_id)
        if (
            attempt is None
            or route is None
            or attempt.state != AttemptState.COMPLETED
            or attempt.canonical_artifact_id != artifact.id
            or artifact.route_snapshot_id != route.id
            or not self._attempt_belongs_to_current_reprocess(meeting, attempt)
        ):
            return None

        expected = self._frozen_meeting_route(meeting).snapshot_draft()
        if not self._route_snapshot_matches(route, expected):
            return None
        stage = self.artifact_store.get_stage_result(attempt.id)
        if (same_audio := self._stage_binds_audio(stage, tracks)) is not None:
            if not same_audio:
                return None
        else:
            # Older commits bind audio through their individual provider results.
            # Require every current source, not just a matching subset of tracks.
            results = self.artifact_store.list_track_stage_results(attempt.id)
            if {item.source_track for item in results} != set(tracks) or any(
                not self._track_result_matches_audio(item, tracks[item.source_track]) for item in results
            ):
                return None
        return artifact.segments

    def _stage_binds_audio(self, stage: Any, tracks: dict[str, Any]) -> bool | None:
        """Whether a stored stage covers exactly these tracks, silent ones included.

        ``None`` means that an older stage did not record its input audio.
        """
        source_audio = stage.evidence.get("sourceAudio") if stage is not None else None
        if source_audio is None:
            return None
        return bool(source_audio == {source: self._track_audio_evidence(track) for source, track in tracks.items()})

    async def _begin_artifact_attempt_async(
        self, meeting: dict[str, Any]
    ) -> tuple[AttemptRecord, str, RecoveryBundle | TrackRecoveryBundle | None, dict[str, Any]]:
        result, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(self._begin_artifact_attempt, meeting)
        )
        if pending_cancel is not None:
            attempt, owner, _recovery, _route = result
            # Let run()'s finally block release the lease after the worker has
            # definitely finished owning its SQLite connection.
            self._active_attempt_lease = (attempt.id, owner)
            raise pending_cancel
        return result

    async def _attempt_lease_heartbeat(self, attempt_id: str, owner: str) -> None:
        """Keep a long-running provider attempt owned without changing its CAS version."""
        terminal_states = {
            AttemptState.COMPLETED,
            AttemptState.SUPERSEDED,
            AttemptState.FAILED,
            AttemptState.CANCELED,
        }
        while True:
            await asyncio.sleep(_ATTEMPT_LEASE_HEARTBEAT_SECONDS)
            renewed = False
            for retry_index, delay_seconds in enumerate(_ATTEMPT_LEASE_RETRY_DELAYS_SECONDS):
                if delay_seconds:
                    await asyncio.sleep(delay_seconds)
                try:
                    current = await asyncio.to_thread(self.artifact_store.require_attempt, attempt_id)
                    if current.state in terminal_states or current.lease_owner != owner:
                        return
                    await asyncio.to_thread(
                        self.artifact_store.renew_attempt_lease,
                        attempt_id,
                        owner=owner,
                        expected_version=current.state_version,
                        ttl_seconds=_ATTEMPT_LEASE_TTL_SECONDS,
                    )
                    renewed = True
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    remaining = len(_ATTEMPT_LEASE_RETRY_DELAYS_SECONDS) - retry_index - 1
                    log = logger.warning if remaining else logger.error
                    log(
                        "Meeting artifact lease renewal failed "
                        f"({remaining} retries remain): {type(exc).__name__}: {exc}"
                    )
            if not renewed:
                # The next regular heartbeat remains well inside the 30-minute
                # lease. This avoids an unbounded tight retry loop during a
                # transient SQLite or shutdown failure.
                continue

    async def _start_attempt_lease_heartbeat(self, attempt_id: str, owner: str) -> None:
        await self._stop_attempt_lease_heartbeat()
        self._active_attempt_lease = (attempt_id, owner)
        self._attempt_lease_heartbeat_task = asyncio.create_task(
            self._attempt_lease_heartbeat(attempt_id, owner),
            name=f"meeting-attempt-lease-{attempt_id[-8:]}",
        )

    async def _stop_attempt_lease_heartbeat(self) -> None:
        task = self._attempt_lease_heartbeat_task
        self._attempt_lease_heartbeat_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning(f"Meeting artifact lease heartbeat stopped with an error: {type(exc).__name__}: {exc}")

    @staticmethod
    def _execution_route_for_snapshot(snapshot: Any) -> dict[str, Any]:
        vocab = str(Config.CUSTOM_VOCAB or "")
        expected = str(snapshot.request_options.get("customVocabularySha256") or "")
        actual = hashlib.sha256(vocab.encode("utf-8")).hexdigest() if vocab else ""
        if expected and actual != expected:
            raise RuntimeError("Meeting recovery needs the same private custom vocabulary used by its frozen route.")
        options = snapshot.request_options
        return {
            "provider": snapshot.provider,
            "model": snapshot.model,
            "language": snapshot.language,
            "custom_vocab": vocab,
            "transport": snapshot.transport,
            "provider_route": options.get("providerRoute"),
            "audio_input_format": options.get("audioInputFormat"),
            "provider_audio_capability_id": options.get("providerAudioCapabilityId"),
            "provider_audio_capability_revision": options.get("providerAudioCapabilityRevision"),
            "audio_input_format_verified": options.get("audioInputFormatVerified"),
            "audio_selection_mode": options.get("audioSelectionMode"),
            "audio_preparation_implementation": options.get("audioPreparationImplementation"),
        }

    def _commit_artifact(
        self,
        *,
        attempt: AttemptRecord,
        owner: str,
        units: list[StageUnit],
        duration_ms: int,
        track_results: list[Any],
        track_derivations: list[Any],
        source_audio: dict[str, dict[str, Any]],
    ) -> tuple[CanonicalSegment, ...]:
        if attempt.state == AttemptState.TRANSCRIBING:
            combined_text = " ".join(unit.text for unit in units)
            _stage, attempt = self.artifact_store.persist_stage_result(
                attempt.id,
                expected_version=attempt.state_version,
                transcript_text=combined_text,
                units=units,
                evidence={
                    "sourceAudio": source_audio,
                    "trackCount": len(track_results),
                    "normalizedIntervalCount": len(units),
                    "nativeSpeakerIntervals": sum(1 for unit in units if unit.speaker_origin == "provider_native"),
                },
                lease_owner=owner,
            )
        if attempt.state == AttemptState.PROVIDER_RESULT_READY:
            attempt = self.artifact_store.transition_attempt(
                attempt.id,
                expected_state=AttemptState.PROVIDER_RESULT_READY,
                expected_version=attempt.state_version,
                new_state=AttemptState.CANONICALIZING,
                lease_owner=owner,
            )
        if attempt.state == AttemptState.CANONICALIZING:
            attempt = self.artifact_store.transition_attempt(
                attempt.id,
                expected_state=AttemptState.CANONICALIZING,
                expected_version=attempt.state_version,
                new_state=AttemptState.COMMITTING,
                lease_owner=owner,
            )
        duration = f"{duration_ms // 3_600_000:d}:{(duration_ms // 60_000) % 60:02d}:{(duration_ms // 1000) % 60:02d}"
        result = self.artifact_store.commit_canonical_artifact(
            attempt.id,
            expected_attempt_version=attempt.state_version,
            expected_head_generation=attempt.expected_head_generation,
            segments=canonical_drafts(units),
            duration=duration,
            inputs=[
                ArtifactInputDraft(
                    "track_stage_result",
                    item.id,
                    item.result_sha256,
                    {"sourceTrack": item.source_track},
                )
                for item in track_results
            ]
            + [
                ArtifactInputDraft(
                    "track_derivation",
                    item.id,
                    item.result_sha256,
                    {
                        "sourceTrack": item.source_track,
                        "derivationKind": item.derivation_kind,
                        "parentStageResultId": item.parent_stage_result_id,
                    },
                )
                for item in track_derivations
            ],
            lease_owner=owner,
        )
        artifact = result.artifact
        if artifact is None and result.head is not None:
            artifact = self.artifact_store.get_artifact(result.head.artifact_id)
        if artifact is None:
            raise RuntimeError("Meeting canonical artifact commit produced no artifact.")
        return artifact.segments

    async def _commit_artifact_async(self, **kwargs: Any) -> tuple[CanonicalSegment, ...]:
        result, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(self._commit_artifact, **kwargs)
        )
        if pending_cancel is not None:
            logger.debug("Cancellation arrived after Meeting canonical commit; completing finalization")
            self._delayed_cancel = pending_cancel
        return result

    async def _transcribe_track(
        self,
        source: str,
        track: PreparedMeetingTrack,
        provider: str,
        execution_route: dict[str, Any],
        attempt: AttemptRecord,
        owner: str,
    ) -> tuple[TrackStageResult | None, Any]:
        """Persist each provider result before another track can begin."""
        path = track.path
        duration_ms = track.duration_ms
        provider_duration_limit = meeting_max_duration_seconds(
            provider,
            str(execution_route.get("model") or ""),
        )
        if provider_duration_limit is not None and duration_ms > provider_duration_limit * 1_000:
            raise ValueError(
                f"{provider} accepts Meeting tracks up to "
                f"{provider_duration_limit // 60} minutes; choose a compatible "
                "final transcription model for this recording."
            )
        parts: list[str] = []

        def on_transcription(text: str, is_final: bool) -> None:
            if is_final and text.strip():
                parts.append(text.strip())

        pipeline = self.pipeline_factory(
            service_name=provider,
            on_status_change=None,
            on_audio_level=None,
            on_transcription=on_transcription,
            on_progress=None,
            enable_speaker_diarization=True,
            direct_file_speaker_diarization=True,
            execution_route=execution_route,
            direct_file_expected_duration_seconds=duration_ms / 1_000.0,
            provider_http_transport=self.provider_http_transport,
        )
        if inspect.isawaitable(pipeline):
            pipeline = await pipeline
        direct_upload = supports_direct_file_upload(provider)
        provider_input = path
        provider_derivative: Path | None = None
        try:
            if direct_upload and execution_route.get("transport") in _DERIVATIVE_TRANSPORTS:
                early = self._provider_derivative_tasks.get(source)
                if early is not None:
                    # A cancellation can arrive between the end of the encoder
                    # and this assignment. Until then the file has its old owner.
                    try:
                        provider_derivative = await early
                    except Exception:
                        self._provider_derivative_tasks.pop(source, None)
                        raise
                    self._provider_derivative_tasks.pop(source, None)
                else:
                    provider_derivative = await self._create_provider_derivative(
                        path,
                        source=source,
                        transport=str(execution_route["transport"]),
                    )
                provider_input = provider_derivative
            if direct_upload:
                await pipeline.transcribe_file_direct(str(provider_input))
            else:
                await pipeline.transcribe_file(str(provider_input))
        finally:
            if provider_derivative is not None:
                provider_derivative.unlink(missing_ok=True)
        text = "\n".join(parts).strip()
        payload = getattr(pipeline, "last_structured_transcript_payload", None)
        provider_units, evidence = stage_units_from_provider(
            provider=provider,
            payload=payload,
            text=text,
            duration_ms=duration_ms,
            source_track=source,
            origin_ms=track.timeline_origin_ms,
        )
        if not provider_units:
            if not text:
                # A canonical Meeting track may legitimately be
                # silent (for example, no remote participant audio
                # on the system loopback). Do not fabricate a
                # segment or fail the other track's valid speech.
                return None, None
            raise ValueError(
                f"The final transcription provider returned text but no usable {source} transcript segments."
            )
        if not text:
            text = "\n".join(unit.text.strip() for unit in provider_units if unit.text.strip()).strip()
        if not text:
            raise ValueError(f"The final transcription provider returned unusable empty {source} transcript segments.")
        track_result = await to_thread_cancellation_barrier(
            self.artifact_store.persist_track_stage_result,
            attempt.id,
            source_track=source,
            expected_version=attempt.state_version,
            transcript_text=text,
            units=provider_units,
            evidence={
                **evidence,
                "sourceAudio": self._track_audio_evidence(track),
            },
            lease_owner=owner,
        )
        return track_result, payload

    @staticmethod
    def _release_meeting_cohere() -> None:
        from src.onnx_stt import keep_model_warm, release_idle_model

        if Config.DEFAULT_STT_SERVICE == "onnx_local" and Config.ONNX_MODEL == cohere.MODEL_ID:
            keep_model_warm(cohere.MODEL_ID)
        else:
            release_idle_model(cohere.MODEL_ID)

    async def run(self, meeting_id: str, progress: ProgressCallback) -> dict[str, Any]:
        self._active_attempt_lease = None
        self._delayed_cancel = None
        try:
            try:
                return await self._run_impl(meeting_id, progress)
            except asyncio.CancelledError:
                if self._playback_mix_task is not None:
                    self._playback_mix_task.cancel()
                raise
            finally:
                await self._settle_local_media()
        finally:
            lease = self._active_attempt_lease
            await self._stop_attempt_lease_heartbeat()
            self._active_attempt_lease = None
            if lease is not None:
                attempt_id, owner = lease
                try:
                    current = await to_thread_cancellation_barrier(self.artifact_store.require_attempt, attempt_id)
                    if current.lease_owner == owner and current.state not in {
                        AttemptState.COMPLETED,
                        AttemptState.SUPERSEDED,
                        AttemptState.FAILED,
                        AttemptState.CANCELED,
                    }:
                        await to_thread_cancellation_barrier(
                            self.artifact_store.release_attempt_lease,
                            attempt_id,
                            owner=owner,
                            expected_version=current.state_version,
                        )
                except Exception:
                    # Recovery also handles expiry; never mask the finalization
                    # result with best-effort lease cleanup.
                    pass

    async def _finish_playback_mix(self, progress: ProgressCallback) -> None:
        """Gate every later Meeting state on the complete playback asset.

        Analysis retries publish ``ready`` without preparing audio again, so the
        mix must be durable before the Meeting may leave ``finalizing``.
        """
        task = self._playback_mix_task
        if task is None:
            return
        if not task.done():
            if self._delayed_cancel is not None:
                # The transcript is durable; a retry only repeats local work.
                raise self._delayed_cancel
            await progress("Finishing playback audio", 0.77)
        try:
            await task
        except Exception as exc:
            raise MeetingPlaybackError(
                "The transcript is saved, but the playback recording could not be created. Try again to finish it."
            ) from exc

    async def _settle_local_media(self) -> None:
        """Join this run's media processes before another owner may touch its files.

        A provider failure still leaves a playable recording, as long as the
        user or shutdown did not cancel the run.
        """
        mix, self._playback_mix_task = self._playback_mix_task, None
        derivatives, self._provider_derivative_tasks = self._provider_derivative_tasks, {}
        for task in derivatives.values():
            task.cancel()
        tasks = [*derivatives.values(), *([mix] if mix is not None else [])]
        pending_cancel: asyncio.CancelledError | None = None
        while any(not task.done() for task in tasks):
            try:
                await asyncio.wait(tasks)
            except asyncio.CancelledError as exc:
                pending_cancel = exc
                if mix is not None and not mix.cancelling():
                    mix.cancel()
        for task in derivatives.values():
            if not task.cancelled() and task.exception() is None:
                with suppress(OSError):
                    task.result().unlink(missing_ok=True)
        if mix is not None and not mix.cancelled() and (error := mix.exception()) is not None:
            logger.warning("Meeting playback mix failed ({})", type(error).__name__)
        if pending_cancel is not None:
            raise pending_cancel

    async def _run_impl(self, meeting_id: str, progress: ProgressCallback) -> dict[str, Any]:
        meeting = await asyncio.to_thread(self.store.get, meeting_id)
        await progress("Preparing durable audio", 0.05)
        tracks: dict[str, PreparedMeetingTrack] = {}
        full_reprocess = bool(full_reprocess_metadata(meeting))
        if full_reprocess:
            tracks = await self._prepare_tracks_from_retained_archive(meeting_id)
        if not tracks:
            self._upload_transport = await asyncio.to_thread(self._first_upload_transport, meeting)
            tracks = await self._prepare_captured_tracks(meeting_id)
            if tracks:
                # Transcription reads the verified tracks, never this mix.
                self._playback_mix_task = asyncio.create_task(
                    self._consolidate_audio_assets(meeting_id, tracks), name=f"meeting-playback-mix-{meeting_id[:8]}"
                )
            elif not full_reprocess:
                await progress("Opening retained Meeting audio", 0.1)
                tracks = await self._prepare_tracks_from_retained_archive(meeting_id, prefer_mix=False)
        if not tracks:
            raise ValueError("No durable Meeting audio is available for finalization.")

        await progress("Creating canonical transcript", 0.2)
        await asyncio.to_thread(self._ensure_transcript_parent, meeting)
        source_mapping = (
            ("microphone", "mic_clean" if "mic_clean" in tracks else "microphone"),
            ("system", "system"),
            ("mixed", "mixed"),
        )
        transcription_tracks = {public: tracks[source] for public, source in source_mapping if source in tracks}
        committed_segments = await to_thread_cancellation_barrier(
            self._completed_artifact_for_current_finalization, meeting, transcription_tracks
        )
        if committed_segments is not None:
            await progress("Recovering committed transcript", 0.7)
            return await self._publish_committed_segments_and_analysis(
                meeting,
                tracks,
                committed_segments,
                progress,
            )
        # A retry may recover a different attempt. Validate each one's audio
        # before reusing paid results, and never query track rows for a new job.
        for retry in (False, True):
            attempt, owner, recovery, execution_route = await self._begin_artifact_attempt_async(meeting)
            await self._start_attempt_lease_heartbeat(attempt.id, owner)
            if isinstance(recovery, RecoveryBundle):
                recovered_stage = recovery.stage_result
                track_results = list(
                    await to_thread_cancellation_barrier(self.artifact_store.list_track_stage_results, attempt.id)
                )
                track_derivations = list(
                    await to_thread_cancellation_barrier(self.artifact_store.list_track_derivations, attempt.id)
                )
            else:
                recovered_stage = None
                track_results = list(recovery.track_results) if recovery else []
                track_derivations = list(recovery.track_derivations) if recovery else []

            by_source = {item.source_track: item for item in track_results}
            stage_is_current = recovered_stage is None
            if recovered_stage is not None:
                # A silent track has no result of its own, so comparing only the
                # stored track results would discard a complete, paid stage.
                same_audio = self._stage_binds_audio(recovered_stage, transcription_tracks)
                stage_is_current = by_source.keys() == transcription_tracks.keys() if same_audio is None else same_audio
            if stage_is_current and all(
                source in transcription_tracks
                and self._track_result_matches_audio(result, transcription_tracks[source])
                for source, result in by_source.items()
            ):
                break
            await self._stop_attempt_lease_heartbeat()
            await to_thread_cancellation_barrier(
                self.artifact_store.transition_attempt,
                attempt.id,
                expected_state=attempt.state,
                expected_version=attempt.state_version,
                new_state=AttemptState.FAILED,
                lease_owner=owner,
                error_code="source_audio_identity_changed",
                error_message="Prepared Meeting audio changed after the persisted provider result.",
            )
            self._active_attempt_lease = None
            if retry:
                raise ValueError("Prepared Meeting audio changed after the persisted provider result.")

        canonical_units: list[StageUnit] = []
        empty_sources: list[str] = []
        if recovered_stage is not None:
            canonical_units = list(recovered_stage.units)
        else:
            # Persist Cohere's results first so neither speaker pass overlaps the
            # meeting-only model. Other providers still finish one track at a time.
            provider = meeting["finalProvider"]
            staged: dict[str, tuple[TrackStageResult | None, Any]] = {}
            pending = transcription_tracks.keys() - by_source.keys()
            transport = str(execution_route.get("transport") or "")
            if transport in _DERIVATIVE_TRANSPORTS and supports_direct_file_upload(provider):
                # Provider calls stay sequential; only the local encoding of
                # the following uploads overlaps the current one.
                for source in [item for item in transcription_tracks if item in pending][1:]:
                    if source not in self._provider_derivative_tasks:
                        self._start_provider_derivative(
                            transcription_tracks[source].path, source=source, transport=transport
                        )
            if pending and provider == "onnx_local" and execution_route.get("model") == cohere.MODEL_ID:
                from src.onnx_stt import model_session

                with model_session(cohere.MODEL_ID) as session:
                    try:
                        for source, track in transcription_tracks.items():
                            if source in pending:
                                staged[source] = await self._transcribe_track(
                                    source, track, provider, execution_route, attempt, owner
                                )
                                if len(staged) < len(pending) and staged[source][0] is not None:
                                    await progress(f"Transcribed {source} audio", 0.4)
                    finally:
                        self._release_meeting_cohere()
                await session.wait_for_eviction()

            derivation_by_source = {
                item.source_track: item
                for item in track_derivations
                if item.derivation_kind == "local_speaker_diarization"
            }
            speaker_start = 0.45 if staged else 0.25
            for index, (source, track) in enumerate(transcription_tracks.items()):
                if source in by_source:
                    track_result, payload = by_source[source], None
                elif source in staged:
                    track_result, payload = staged.pop(source)
                else:
                    track_result, payload = await self._transcribe_track(
                        source, track, provider, execution_route, attempt, owner
                    )
                if track_result is None:
                    empty_sources.append(source)
                    await progress(
                        f"No {source} speech detected; continuing with other tracks",
                        0.25 + (index + 1) * 0.25,
                    )
                    continue
                if source not in by_source:
                    track_results.append(track_result)

                selected_units = list(track_result.units)
                native_speaker_evidence = bool(track_result.evidence.get("nativeSpeakerEvidence"))
                derivation = derivation_by_source.get(source)
                if derivation is not None:
                    selected_units = list(derivation.units)
                elif (
                    not native_speaker_evidence
                    and track_result.evidence.get("diarizationFallback") != "diarization_unavailable"
                    and self.speaker_diarizer is not None
                    and Config.SPEAKER_DIARIZATION_FALLBACK_ENABLED
                    and await diarization_component_installed(self.speaker_diarizer)
                ):
                    speaker_progress = max(speaker_start, 0.25 + index * 0.25)
                    await progress("Separating speakers locally...", speaker_progress)
                    normalized_words = None
                    if source in by_source:
                        normalized_words = [
                            {
                                "text": unit.text,
                                "startMs": unit.start_ms,
                                "endMs": unit.end_ms,
                                "speaker": "",
                                "confidence": None,
                                "alignmentQuality": str(
                                    getattr(unit.alignment_quality, "value", unit.alignment_quality)
                                ),
                                "concatenate": False,
                            }
                            for unit in track_result.units
                        ]
                    try:
                        fallback_segments, _turns = await self.speaker_diarizer.transcribe_with_fallback_speakers(
                            audio_path=track.path,
                            provider=meeting["finalProvider"],
                            payload=payload,
                            text=track_result.transcript_text,
                            source=source,
                            timeline_origin_ms=track.timeline_origin_ms,
                            normalized_words=normalized_words,
                        )
                    except DiarizationIneligibleError:
                        fallback_segments = []
                        await progress(
                            "Local speaker separation skipped above 60 minutes; use native diarization",
                            speaker_progress,
                        )
                    except Exception as exc:
                        # Optional post-processing must never cost the finished
                        # provider transcript.
                        logger.warning(
                            "Local Meeting speaker separation failed; keeping the provider transcript (error_type={})",
                            type(exc).__name__,
                        )
                        fallback_segments = []
                    if fallback_segments:
                        selected_units = list(stage_units_from_local_segments(fallback_segments, source_track=source))
                        diarizer_status = self.speaker_diarizer.status()
                        derivation = await to_thread_cancellation_barrier(
                            self.artifact_store.persist_track_derivation,
                            attempt.id,
                            parent_stage_result_id=track_result.id,
                            source_track=source,
                            derivation_kind="local_speaker_diarization",
                            expected_version=attempt.state_version,
                            units=selected_units,
                            evidence={
                                "engine": str(diarizer_status.get("engine") or "sherpa-onnx"),
                                "engineVersion": str(diarizer_status.get("version") or ""),
                                "model": str(diarizer_status.get("segmentationModel") or ""),
                                "workerVersion": str(diarizer_status.get("workerVersion") or ""),
                                "parentStageResultSha256": track_result.result_sha256,
                                "segmentCount": len(selected_units),
                            },
                            lease_owner=owner,
                        )
                        track_derivations.append(derivation)
                        derivation_by_source[source] = derivation
                canonical_units.extend(selected_units)
                await progress(f"Transcribed {source} audio", 0.25 + (index + 1) * 0.25)

        if not canonical_units:
            empty_label = ", ".join(empty_sources) if empty_sources else "all available"
            raise ValueError(
                f"The final transcription provider returned no speech on any canonical Meeting track ({empty_label})."
            )
        canonical_units = await asyncio.to_thread(self._remove_cross_track_echoes, canonical_units)
        canonical_units.sort(key=lambda unit: (unit.start_ms, unit.source_track != "microphone"))
        artifact_segments = await self._commit_artifact_async(
            attempt=attempt,
            owner=owner,
            units=canonical_units,
            duration_ms=max(
                (track.timeline_origin_ms + track.duration_ms for track in tracks.values()),
                default=0,
            ),
            track_results=track_results,
            track_derivations=track_derivations,
            source_audio={source: self._track_audio_evidence(track) for source, track in transcription_tracks.items()},
        )
        return await self._publish_committed_segments_and_analysis(
            meeting,
            tracks,
            artifact_segments,
            progress,
        )

    async def _publish_committed_segments_and_analysis(
        self,
        meeting: dict[str, Any],
        tracks: dict[str, PreparedMeetingTrack],
        artifact_segments: tuple[CanonicalSegment, ...],
        progress: ProgressCallback,
    ) -> dict[str, Any]:
        """Project a committed canonical artifact and finish local post-processing."""

        meeting_id = str(meeting["id"])
        projected = [
            {
                "id": segment.segment_id,
                "revision": "canonical",
                "source": segment.source_track,
                "providerSegmentId": segment.provider_native_id,
                # MeetingStore speaker ids are globally keyed entities; the
                # artifact's provider-local key must not be reused as that id.
                "speakerId": None,
                # A non-diarized microphone track still has one authoritative
                # source identity: the local microphone. Giving that track the
                # neutral ``You`` label lets MeetingStore create a stable
                # speaker entity so local Voice Intelligence can compare it.
                # This does not claim that multiple people sharing the device
                # were diarized; provider/local speaker labels still win when
                # they exist.
                "speakerLabel": segment.speaker_label or ("You" if segment.source_track == "microphone" else ""),
                "startMs": segment.start_ms,
                "endMs": segment.end_ms,
                "text": segment.text,
                "alignmentQuality": segment.alignment_quality.value,
                "isFinal": True,
                "sequence": segment.order_index,
            }
            for segment in artifact_segments
        ]
        is_full_reprocess = bool(full_reprocess_metadata(meeting))
        await to_thread_cancellation_barrier(
            self.store.replace_segments,
            meeting_id,
            "canonical",
            projected,
            advance_transcript_version_on_change=is_full_reprocess,
            reset_speaker_identity_on_change=is_full_reprocess,
        )

        if meeting.get("voiceLibraryEnabled") and self.speaker_model is not None:
            await progress("Building local speaker profiles", 0.76)
            await self._apply_speaker_intelligence(meeting_id, tracks)
        await self._finish_playback_mix(progress)

        if meeting.get("autoAnalyze", True):
            await to_thread_cancellation_barrier(self.store.transition, meeting_id, "analyzing")
            await progress("Generating cited decisions and action items", 0.8)
            detail = await asyncio.to_thread(self.store.detail, meeting_id)

            async def analysis_progress(status: str, fraction: float) -> None:
                await progress(status, 0.8 + 0.18 * fraction)

            ready = await self.analyze_and_publish(
                self.store,
                meeting,
                detail["segments"],
                detail["notes"],
                generate=self.text_generator,
                on_progress=analysis_progress,
            )
            message = "Meeting ready"
        else:
            ready = await to_thread_cancellation_barrier(self._publish_ready, self.store, meeting)
            message = "Transcript ready; analysis is available on demand"
        await self._compact_ready_audio(meeting_id)
        await progress(message, 1.0)
        return ready

    @classmethod
    async def analyze_and_publish(
        cls,
        store: MeetingStore,
        meeting: dict[str, Any],
        segments: list[dict[str, Any]],
        notes: list[dict[str, Any]],
        *,
        generate: Callable[..., Awaitable[str]],
        on_progress: ProgressCallback,
    ) -> dict[str, Any]:
        """Run automatic and on-demand analysis with the same cache and commit boundary."""
        meeting_id, model = meeting["id"], meeting["analysisModel"]
        cache_key = {"model": model, "schema_version": MEETING_ANALYSIS_SCHEMA_VERSION}

        async def cache_get(stage: str, digest: str) -> dict[str, Any] | None:
            return await asyncio.to_thread(
                store.get_analysis_chunk, meeting_id, stage=stage, input_sha256=digest, **cache_key
            )

        async def cache_put(stage: str, digest: str, payload: dict[str, Any]) -> None:
            await to_thread_cancellation_barrier(
                store.put_analysis_chunk, meeting_id, stage=stage, input_sha256=digest, payload=payload, **cache_key
            )

        analysis = await analyze_meeting(
            meeting["title"],
            segments,
            notes,
            model=model,
            generate=generate,
            cache_get=cache_get,
            cache_put=cache_put,
            on_progress=on_progress,
            fallback_language=str(meeting.get("language") or ""),
        )
        return await to_thread_cancellation_barrier(cls._publish_ready, store, meeting, analysis)

    async def _compact_ready_audio(self, meeting_id: str) -> None:
        try:
            await to_thread_cancellation_barrier(compact_ready_meeting_audio, self.store, self.audio_root, meeting_id)
        except Exception as exc:
            # Ready is already durable. Startup can finish interrupted cleanup.
            logger.warning("Meeting audio cleanup deferred for {}: {}", meeting_id, type(exc).__name__)

    @staticmethod
    def _publish_ready(
        store: MeetingStore, meeting: dict[str, Any], analysis: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if analysis is not None:
            store.save_output(
                meeting["id"],
                kind="analysis",
                schema_version=MEETING_ANALYSIS_SCHEMA_VERSION,
                payload=analysis,
                transcript_revision="canonical",
                provider=meeting["analysisModel"],
            )
        summary = str((analysis or {}).get("executiveSummary") or "")
        existing = database.get_transcript(str(meeting["id"]))
        if existing is not None and str(existing.get("content") or "").strip():
            # CanonicalArtifactStore already owns content, preview, duration,
            # status, and timestamps. Analysis may update only its independent
            # summary lifecycle; rewriting content here would create a second
            # renderer and break the one-truth contract.
            database.update_transcript_summary_state(
                meeting["id"],
                status="completed" if summary else "idle",
                error="",
                summary=summary,
                step="Ready",
            )
        else:
            # Only legacy meetings without a canonical projection require a full read.
            MeetingFinalizer._publish_legacy_transcript(meeting, store.detail(meeting["id"]), summary)
        return store.transition(meeting["id"], "ready")

    @staticmethod
    def _publish_legacy_transcript(meeting: dict[str, Any], detail: dict[str, Any], summary: str) -> None:
        segments = detail.get("segments", [])
        content = "\n\n".join(
            f"[{int(item['startMs']) // 60000}:{(int(item['startMs']) // 1000) % 60:02d}] "
            f"{item.get('speakerLabel') or item.get('source', 'Meeting')}: {item.get('text', '')}"
            for item in segments
        )
        duration_ms = max((int(item.get("endMs", 0)) for item in segments), default=0)
        duration = f"{duration_ms // 3_600_000:d}:{(duration_ms // 60_000) % 60:02d}:{(duration_ms // 1000) % 60:02d}"
        created_at = str(meeting.get("createdAt") or meeting.get("startedAt") or "")
        database.save_transcript(
            {
                "id": meeting["id"],
                "title": meeting["title"],
                "date": created_at,
                "duration": duration,
                "status": "completed",
                "type": "meeting",
                "language": meeting.get("language", "auto"),
                "step": "Ready",
                "sourceUrl": "",
                "channel": "Meeting",
                "thumbnailUrl": "",
                "content": content,
                "createdAt": created_at,
                "updatedAt": detail.get("updatedAt") or created_at,
                "summary": summary,
                "summaryStatus": "completed" if summary else "idle",
                "summaryError": "",
                "summaryUpdatedAt": (detail.get("updatedAt") or created_at) if summary else "",
            }
        )

    async def _apply_speaker_intelligence(self, meeting_id: str, tracks: dict[str, PreparedMeetingTrack]) -> None:
        if self.speaker_model is None:
            return
        library_enabled = getattr(self.store, "speaker_library_enabled", None)
        if callable(library_enabled) and not await asyncio.to_thread(library_enabled):
            return
        detail = await asyncio.to_thread(self.store.detail, meeting_id)
        scheduled_per_speaker: dict[str, int] = {}
        candidates_by_track: dict[str, list[dict[str, Any]]] = {}
        for segment in detail["segments"]:
            if segment["source"] not in {"microphone", "system"}:
                continue
            speaker_id = str(segment.get("speakerId") or "")
            if not speaker_id or int(segment["endMs"]) - int(segment["startMs"]) < 2_000:
                continue
            if scheduled_per_speaker.get(speaker_id, 0) >= 3:
                continue
            track_key = (
                "system" if segment["source"] == "system" else ("mic_clean" if "mic_clean" in tracks else "microphone")
            )
            if track_key not in tracks:
                continue
            candidates_by_track.setdefault(track_key, []).append(segment)
            scheduled_per_speaker[speaker_id] = scheduled_per_speaker.get(speaker_id, 0) + 1

        for track_key, segments in candidates_by_track.items():
            track = tracks.get(track_key)
            if track is None:
                continue
            temporary_dir: Path | None = None
            try:
                # Segment, then the audio for the voiceprint and for the preview.
                segment_windows: list[tuple[dict[str, Any], Path, int, int, Path, int, int]] = []
                if track.path.suffix.lower() == ".wav":
                    for segment in segments:
                        start_ms = max(0, int(segment["startMs"]) - track.timeline_origin_ms)
                        end_ms = max(start_ms, int(segment["endMs"]) - track.timeline_origin_ms)
                        segment_windows.append((segment, track.path, start_ms, end_ms, track.path, start_ms, end_ms))
                else:
                    temporary_dir = self._new_voice_reprocess_temp_dir()
                    clips: list[tuple[Path, int, int, Path]] = []
                    for segment in segments:
                        start_ms = max(0, int(segment["startMs"]) - track.timeline_origin_ms)
                        end_ms = max(start_ms, int(segment["endMs"]) - track.timeline_origin_ms)
                        duration_ms = min(60_000, max(2_000, end_ms - start_ms))
                        clip_path = preview_path = temporary_dir / f"{uuid4().hex}.wav"
                        clips.append((track.path, start_ms, duration_ms, clip_path))
                        preview_ms = duration_ms
                        if end_ms - start_ms > duration_ms:
                            # The preview comes from the middle of the whole segment.
                            preview_ms = 10_000
                            preview_path = temporary_dir / f"{uuid4().hex}.wav"
                            preview_start_ms = start_ms + (end_ms - start_ms - preview_ms) // 2
                            clips.append((track.path, preview_start_ms, preview_ms, preview_path))
                        segment_windows.append((segment, clip_path, 0, duration_ms, preview_path, 0, preview_ms))
                    await self._extract_pcm_clips(clips)
                for (
                    segment,
                    extraction_path,
                    start_ms,
                    end_ms,
                    preview_path,
                    preview_start_ms,
                    preview_end_ms,
                ) in segment_windows:
                    speaker_id = str(segment.get("speakerId") or "")
                    try:
                        embedding = await self.speaker_model.extract(extraction_path, start_ms, end_ms)
                        registration = await to_thread_cancellation_barrier(
                            self.store.register_speaker_embedding,
                            meeting_id,
                            speaker_id,
                            str(segment["id"]),
                            embedding,
                            quality=1.0,
                        )
                        save_preview = getattr(self.store, "save_speaker_profile_preview", None)
                        profile_id = str((registration or {}).get("profileId") or "")
                        if profile_id and callable(save_preview):
                            preview_audio, preview_duration_ms = await asyncio.to_thread(
                                voice_reference_wav_from_file,
                                str(preview_path),
                                preview_start_ms,
                                preview_end_ms,
                            )
                            await to_thread_cancellation_barrier(
                                save_preview,
                                profile_id,
                                preview_audio,
                                duration_ms=preview_duration_ms,
                                source=str(segment["source"]),
                                replace=False,
                            )
                    except Exception:
                        # Voiceprints are optional; transcript finalization remains authoritative.
                        continue
            except Exception:
                # A track-level decode failure cannot invalidate the transcript.
                continue
            finally:
                if temporary_dir is not None:
                    shutil.rmtree(temporary_dir, ignore_errors=True)

    async def reprocess_speaker_identity(self, meeting_id: str) -> dict[str, Any]:
        """Refresh local Voice matches without rerunning STT or analysis.

        Every bounded audio window is decoded and embedded before the store is
        allowed to mutate.  A media/model failure therefore preserves the
        canonical transcript and all previous identity evidence byte-for-byte.
        ``MeetingStore.rematch_speaker_embeddings`` performs the eventual
        evidence swap in one SQLite transaction and never touches confirmed
        Outlook participant fields.
        """

        if self.speaker_model is None or not bool(self.speaker_model.status().get("installed")):
            raise ValueError("Install the local Voice Library model first.")
        library_enabled = getattr(self.store, "speaker_library_enabled", None)
        if callable(library_enabled) and not await asyncio.to_thread(library_enabled):
            raise ValueError("Turn on Voice Library before recognizing speakers.")

        detail = await asyncio.to_thread(self.store.detail, meeting_id)
        if str(detail.get("state") or "") not in {"ready", "analysis_failed"}:
            raise ValueError("Speaker recognition is available after Meeting processing finishes.")
        final_dir = self.audio_root / meeting_id / "final"
        assets = {str(item.get("kind") or ""): item for item in detail.get("audioAssets", []) if isinstance(item, dict)}
        source_paths: dict[str, Path] = {}
        for source, kind, filename in (
            ("microphone", "playback_microphone", "microphone.opus"),
            ("system", "playback_system", "system.opus"),
        ):
            asset = assets.get(kind)
            if asset is None:
                continue
            expected_path = (final_dir / filename).resolve()
            try:
                persisted_path = (self.audio_root / str(asset.get("relativePath") or "")).resolve()
                expected_size = int(asset.get("byteSize") or 0)
                expected_sha256 = str(asset.get("sha256") or "")
                if (
                    persisted_path != expected_path
                    or not persisted_path.is_file()
                    or expected_size <= 0
                    or persisted_path.stat().st_size != expected_size
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
                ):
                    raise ValueError
                actual_sha256 = await asyncio.to_thread(self._sha256_file, persisted_path)
                if actual_sha256 != expected_sha256:
                    raise ValueError
            except (OSError, TypeError, ValueError) as exc:
                raise ValueError("Retained speaker audio failed its integrity check.") from exc
            source_paths[source] = persisted_path
        mix = assets.get("playback_mix")
        if mix is not None:
            mix_source = retained_mix_source(mix)
            if mix_source is not None and mix_source in {"microphone", "system"} and mix_source not in source_paths:
                source_paths[mix_source] = await asyncio.to_thread(retained_mix_path, self.audio_root, meeting_id, mix)
        scheduled_per_speaker: dict[str, int] = {}
        candidates: list[dict[str, Any]] = []
        virtual_microphone_speaker_id = hashlib.sha256(
            f"{meeting_id}\0canonical\0microphone\0you".encode()
        ).hexdigest()[:32]
        for segment in detail.get("segments", []):
            source = str(segment.get("source") or "")
            if source not in source_paths or not source_paths[source].is_file():
                continue
            start_ms = max(0, int(segment.get("startMs") or 0))
            end_ms = max(start_ms, int(segment.get("endMs") or start_ms))
            if end_ms - start_ms < 2_000:
                continue
            speaker_id = str(segment.get("speakerId") or "")
            speaker_label = str(segment.get("speakerLabel") or "")
            if not speaker_id and source == "microphone":
                # Track provenance tells us only that this is the local mic,
                # not how many people were physically near it.  Use one
                # neutral source speaker without claiming diarization.
                speaker_id = virtual_microphone_speaker_id
                speaker_label = "You"
            if not speaker_id:
                continue
            if scheduled_per_speaker.get(speaker_id, 0) >= 3:
                continue
            duration_ms = min(10_000, end_ms - start_ms)
            clip_start_ms = start_ms + max(0, ((end_ms - start_ms) - duration_ms) // 2)
            candidates.append(
                {
                    "speakerId": speaker_id,
                    "speakerLabel": speaker_label,
                    "segmentId": str(segment.get("id") or ""),
                    "source": source,
                    "startMs": clip_start_ms,
                    "durationMs": duration_ms,
                    "path": source_paths[source],
                }
            )
            scheduled_per_speaker[speaker_id] = scheduled_per_speaker.get(speaker_id, 0) + 1
        if not candidates:
            raise ValueError("No retained speaker audio is available for local recognition.")

        observations: list[dict[str, Any]] = []
        temporary_dir = self._new_voice_reprocess_temp_dir()
        try:
            clip_targets = [temporary_dir / f"{uuid4().hex}.wav" for _ in candidates]
            await self._extract_pcm_clips(
                [
                    (
                        candidate["path"],
                        int(candidate["startMs"]),
                        int(candidate["durationMs"]),
                        target,
                    )
                    for candidate, target in zip(candidates, clip_targets, strict=True)
                ]
            )
            for candidate, temporary in zip(candidates, clip_targets, strict=True):
                embedding = await self.speaker_model.extract(temporary, 0, int(candidate["durationMs"]))
                observations.append(
                    {
                        "speakerId": candidate["speakerId"],
                        "speakerLabel": candidate["speakerLabel"],
                        "segmentId": candidate["segmentId"],
                        "source": candidate["source"],
                        "embedding": embedding,
                        "quality": 1.0,
                    }
                )
        finally:
            shutil.rmtree(temporary_dir, ignore_errors=True)

        return await asyncio.to_thread(
            self.store.rematch_speaker_embeddings,
            meeting_id,
            observations,
        )
