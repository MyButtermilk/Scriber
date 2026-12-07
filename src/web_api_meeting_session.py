"""Meeting capture resume/settle, live transcription streaming, PCM/checkpoint callbacks, and finalization."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC
from typing import Any

from src.api.meeting_capture_routes import MeetingCaptureOutcome
from src.core.rest_contracts import REST_API_VERSION
from src.core.ws_contracts import (
    meeting_audio_level_event,
    meeting_checkpoint_event,
    meeting_live_status_event,
    meeting_progress_event,
    meeting_segment_event,
    meeting_state_event,
)
from src.data.audio_admission_store import AudioAdmissionConflict
from src.data.meeting_import_store import MeetingImportStatus
from src.data.meeting_store import InvalidMeetingTransition, MeetingConflict, MeetingNotFound
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.pcm_audio import pcm16le_rms
from src.runtime.support_bundle import redact_text
from src.soniox_region import soniox_realtime_websocket_url
from src.web_api_meeting_helpers import _MeetingCaptureOwnership, _MeetingCaptureSetupError
from src.web_api_models import TranscriptRecord


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiMeetingSessionMixin:
    """Meeting capture resume/settle, live transcription streaming, PCM/checkpoint callbacks, and finalization."""

    async def resume_meeting_capture(self, meeting_id: str) -> MeetingCaptureOutcome:
        try:
            current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
        except MeetingNotFound:
            return MeetingCaptureOutcome(status=404, payload={"message": "Meeting not found"})
        if current.get("state") not in {"paused", "interrupted"}:
            return MeetingCaptureOutcome(
                status=409,
                payload={"message": f"Meeting cannot resume from {current.get('state', 'unknown')}."},
            )

        async with _wa()._audio_admission_lock(self):
            if self._is_listening or self._is_stopping:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Stop Live Mic before resuming this meeting."},
                )
            if self._meeting_device_test_active:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Wait for the Meeting device test to finish."},
                )
            if bool(getattr(self, "_voice_enrollment_active", False)):
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Wait for the Voice Library sample to finish."},
                )
            if await _wa()._active_meeting_audio_conflict(self, allow_meeting_id=meeting_id) is not None:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Finish the active meeting before resuming this one."},
                )
            try:
                current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
            except MeetingNotFound:
                return MeetingCaptureOutcome(status=404, payload={"message": "Meeting not found"})
            current_state = str(current.get("state") or "unknown")
            if current_state not in {"paused", "interrupted"}:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": f"Meeting can no longer resume from {current_state}."},
                )
            registry = _wa()._meeting_capture_ownership_registry(self)
            ownership = registry.get(meeting_id)
            if ownership is None or ownership.cleanup_complete:
                ownership = _MeetingCaptureOwnership(
                    failure_state="interrupted",
                    meeting_id=meeting_id,
                )
                ownership.identity_settled.set()
                registry[meeting_id] = ownership
            try:
                await _wa()._claim_persistent_audio(
                    self,
                    owner_kind="meeting",
                    owner_id=meeting_id,
                    loss_handler=_wa()._meeting_audio_loss_handler(self, ownership),
                )
            except AudioAdmissionConflict:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Another Scriber controller owns native audio capture."},
                )
            if current_state == "paused":
                return await _wa().ScriberWebController._resume_paused_meeting_capture(
                    self,
                    meeting_id,
                    current,
                    ownership,
                )
            return await _wa().ScriberWebController._resume_interrupted_meeting_capture(
                self,
                meeting_id,
                current,
                ownership,
            )

    async def _resume_paused_meeting_capture(
        self,
        meeting_id: str,
        current: dict[str, Any],
        ownership: _MeetingCaptureOwnership,
    ) -> MeetingCaptureOutcome:
        ownership.failure_state = "interrupted"
        ownership.capture_id = ""
        ownership.native_capture_started = False
        ownership.recorder = None
        ownership.live_transcriber = None
        ownership.resume_prewarm = True
        ownership.cleanup_complete = False
        ownership.identity_settled.set()
        capture_metadata = dict(current.get("captureMetadata", {}))
        selection = capture_metadata.get("deviceSelection", {})
        if not isinstance(selection, dict):
            selection = {}
        try:
            async with ownership.setup_lock:
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting resume.",
                    )
                response, pending_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        _wa().call_shell_ipc,
                        "audioMeetingResume",
                        {
                            "meetingId": meeting_id,
                            "captureId": capture_metadata.get("captureId"),
                            "aecEnabled": bool(current.get("aecEnabled", True)),
                            "microphoneNativeEndpointIdHash": str(selection.get("microphoneNativeEndpointIdHash", "")),
                            "renderNativeEndpointIdHash": str(selection.get("renderNativeEndpointIdHash", "")),
                        },
                        timeout_seconds=4.0,
                    )
                )
                native_payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
                if response.get("success"):
                    ownership.native_capture_started = True
                    ownership.capture_id = str(native_payload.get("captureId") or "")
            if pending_cancel is not None:
                raise pending_cancel
            if ownership.loss_requested:
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed during Meeting resume.",
                )
            if not response.get("success"):
                ownership.resume_prewarm = False
                return MeetingCaptureOutcome(
                    status=503,
                    payload={"message": str(response.get("fallbackReason") or "Meeting capture resume failed")},
                )

            ownership.capture_id, sources = _wa()._validated_meeting_native_capture_payload(native_payload)
            pause_start_ms = int(capture_metadata.get("pauseStartedAtMs") or 0)
            pause_started_raw = str(capture_metadata.get("pauseStartedAtUtc") or "")
            try:
                pause_started = _wa().datetime.fromisoformat(pause_started_raw.replace("Z", "+00:00"))
                gap_duration_ms = max(
                    0,
                    round((_wa().datetime.now(UTC) - pause_started.astimezone(UTC)).total_seconds() * 1000),
                )
            except TypeError, ValueError:
                gap_duration_ms = 0
            gap_end_ms = pause_start_ms + gap_duration_ms
            await to_thread_cancellation_barrier(
                self._meeting_store.add_audio_gap,
                meeting_id,
                source="all",
                started_at_ms=pause_start_ms,
                ended_at_ms=gap_end_ms,
                reason="pause",
            )
            for source in sources:
                if isinstance(source, dict):
                    source["timelineOffsetMs"] = max(int(source.get("timelineOffsetMs", 0) or 0), gap_end_ms)

            live_preview_ref: dict[str, Any] = {"transcriber": None}

            def recorder_callback(source, pcm, _header):
                return self.on_meeting_pcm(meeting_id, live_preview_ref["transcriber"], source, pcm)

            async with ownership.setup_lock:
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting resume persistence.",
                    )
                recorder = self._meeting_recorders.get(meeting_id)
                if recorder is None:
                    recorder = _wa().MeetingAudioRecorder(
                        meeting_id,
                        _wa().data_dir() / "meetings",
                        self._meeting_store,
                        sample_rate=int(native_payload.get("sampleRate") or 16_000),
                        on_pcm=recorder_callback,
                        on_checkpoint=lambda checkpoint: self.on_meeting_checkpoint(meeting_id, checkpoint),
                    )
                else:
                    recorder.on_pcm = recorder_callback
                ownership.recorder = recorder
                try:
                    recorder.start(sources)
                except Exception as exc:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="frame_recorder_resume_failed",
                        message=f"Meeting audio persistence could not resume ({type(exc).__name__}).",
                    ) from exc
                self._meeting_recorders[meeting_id] = recorder
            if ownership.loss_requested:
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed after Meeting resume persistence started.",
                )
            timeline_started_at_utc = _wa().datetime.now(UTC).isoformat()
            live_preview, live_preview_degraded = await _wa()._start_meeting_live_preview_best_effort(
                self,
                current,
                timeline_offsets={"microphone": gap_end_ms, "system": gap_end_ms},
            )
            if not await _wa()._adopt_meeting_live_preview(self, ownership, live_preview):
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed during Meeting resume preview setup.",
                )
            live_preview_ref["transcriber"] = live_preview
            for key in ("captureId", "sampleRate", "frameDurationMs", "aecActive", "aecRequested"):
                if key in native_payload:
                    capture_metadata[key] = native_payload[key]
            capture_metadata.pop("pauseStartedAtMs", None)
            capture_metadata.pop("pauseStartedAtUtc", None)
            capture_metadata["timelineOffsetMs"] = gap_end_ms
            capture_metadata["timelineStartedAtUtc"] = timeline_started_at_utc
            capture_metadata["livePreview"] = _wa()._meeting_live_preview_metadata(
                current,
                degraded=live_preview_degraded,
                error_code="live_stt_resume_failed",
            )
            async with ownership.setup_lock:
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting resume committed.",
                    )
                updated, pending_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        self._meeting_store.transition,
                        meeting_id,
                        "recording",
                        error_code=("live_stt_resume_failed" if live_preview_degraded else ""),
                        error_message=(
                            "Live transcription is unavailable. Durable local audio recording continues."
                            if live_preview_degraded
                            else ""
                        ),
                        capture_metadata=capture_metadata,
                    )
                )
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed while Meeting resume committed.",
                    )
            meeting_claim = _wa()._meeting_audio_claim(self, meeting_id)
            if not await _wa()._mark_meeting_capture_durable_if_owned(self, ownership, meeting_claim):
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed before Meeting resume became durable.",
                )
            if pending_cancel is not None:
                raise pending_cancel
            self.start_meeting_capture_watchdog(meeting_id, str(capture_metadata.get("captureId") or ""))
            await self.broadcast(meeting_state_event(updated))
            if live_preview_degraded:
                for source in ("microphone", "system"):
                    await self.broadcast(meeting_live_status_event(meeting_id, source, "degraded", 0))
            return MeetingCaptureOutcome(
                status=200,
                payload={**updated, "apiVersion": REST_API_VERSION},
            )
        except asyncio.CancelledError:
            await _wa()._cleanup_and_release_meeting_capture_barrier(
                self,
                ownership,
                error_code="meeting_resume_canceled",
                error_message="Meeting resume was interrupted; saved audio remains available.",
            )
            raise
        except _MeetingCaptureSetupError as exc:
            failed = await _wa()._cleanup_and_release_meeting_capture_barrier(
                self,
                ownership,
                error_code=exc.code,
                error_message=exc.message,
            )
            return MeetingCaptureOutcome(
                status=exc.status,
                payload={
                    "message": (failed or {}).get("errorMessage") or exc.message,
                    "meeting": failed,
                    "apiVersion": REST_API_VERSION,
                },
            )
        except Exception as exc:
            _wa().logger.exception("Paused Meeting resume failed")
            message = f"Saved meeting audio is intact; capture resume failed ({type(exc).__name__})."
            failed = await _wa()._cleanup_and_release_meeting_capture_barrier(
                self,
                ownership,
                error_code="meeting_resume_failed",
                error_message=message,
            )
            return MeetingCaptureOutcome(
                status=503,
                payload={
                    "message": (failed or {}).get("errorMessage") or message,
                    "meeting": failed,
                    "apiVersion": REST_API_VERSION,
                },
            )

    async def _resume_interrupted_meeting_capture(
        self,
        meeting_id: str,
        current: dict[str, Any],
        ownership: _MeetingCaptureOwnership,
    ) -> MeetingCaptureOutcome:
        metadata = dict(current.get("captureMetadata", {}))
        selection = metadata.get("deviceSelection", {})
        if not isinstance(selection, dict):
            selection = {}
        offset_ms = max(
            await asyncio.to_thread(self._meeting_store.next_audio_offset_ms, meeting_id, "microphone"),
            await asyncio.to_thread(self._meeting_store.next_audio_offset_ms, meeting_id, "mic_clean"),
            await asyncio.to_thread(self._meeting_store.next_audio_offset_ms, meeting_id, "system"),
        )
        gap_end_ms = offset_ms + 1
        ownership.failure_state = "interrupted"
        ownership.capture_id = ""
        ownership.native_capture_started = False
        ownership.recorder = None
        ownership.live_transcriber = None
        ownership.resume_prewarm = True
        ownership.cleanup_complete = False
        ownership.identity_settled.set()
        try:
            async with ownership.setup_lock:
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting recovery.",
                    )
                await self._pause_idle_mic_prewarm_for_capture()
                response, pending_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        _wa().call_shell_ipc,
                        "audioMeetingResume",
                        {
                            "meetingId": meeting_id,
                            "aecEnabled": bool(current.get("aecEnabled", True)),
                            "microphoneNativeEndpointIdHash": str(selection.get("microphoneNativeEndpointIdHash", "")),
                            "renderNativeEndpointIdHash": str(selection.get("renderNativeEndpointIdHash", "")),
                        },
                        timeout_seconds=4.0,
                    )
                )
                native_payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
                if response.get("success"):
                    ownership.native_capture_started = True
                    ownership.capture_id = str(native_payload.get("captureId") or "")
            if pending_cancel is not None:
                raise pending_cancel
            if ownership.loss_requested:
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed during Meeting recovery.",
                )
            if not response.get("success"):
                raise _MeetingCaptureSetupError(
                    status=503,
                    code=str(response.get("errorCode") or "meeting_resume_failed"),
                    message=str(response.get("fallbackReason") or "Meeting capture resume failed."),
                )
            ownership.capture_id, sources = _wa()._validated_meeting_native_capture_payload(native_payload)
            for source in sources:
                if isinstance(source, dict):
                    source["timelineOffsetMs"] = gap_end_ms
            live_preview_ref: dict[str, Any] = {"transcriber": None}
            async with ownership.setup_lock:
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting recovery persistence.",
                    )
                recorder = _wa().MeetingAudioRecorder(
                    meeting_id,
                    _wa().data_dir() / "meetings",
                    self._meeting_store,
                    sample_rate=int(native_payload.get("sampleRate") or 16_000),
                    on_pcm=lambda source, pcm, _header: self.on_meeting_pcm(
                        meeting_id,
                        live_preview_ref["transcriber"],
                        source,
                        pcm,
                    ),
                    on_checkpoint=lambda checkpoint: self.on_meeting_checkpoint(meeting_id, checkpoint),
                )
                ownership.recorder = recorder
                try:
                    recorder.start(sources)
                except Exception as exc:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="frame_recorder_resume_failed",
                        message=f"Meeting audio persistence could not resume ({type(exc).__name__}).",
                    ) from exc
                self._meeting_recorders[meeting_id] = recorder
            if ownership.loss_requested:
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed after Meeting recovery persistence started.",
                )
            timeline_started_at_utc = _wa().datetime.now(UTC).isoformat()
            live_preview, live_preview_degraded = await _wa()._start_meeting_live_preview_best_effort(
                self,
                current,
                timeline_offsets={"microphone": gap_end_ms, "system": gap_end_ms},
            )
            if not await _wa()._adopt_meeting_live_preview(self, ownership, live_preview):
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed during Meeting recovery preview setup.",
                )
            live_preview_ref["transcriber"] = live_preview
            await to_thread_cancellation_barrier(
                self._meeting_store.add_audio_gap,
                meeting_id,
                source="all",
                started_at_ms=offset_ms,
                ended_at_ms=gap_end_ms,
                reason="crash-recovery",
            )
            for key in ("captureId", "sampleRate", "frameDurationMs", "aecActive", "aecRequested"):
                if key in native_payload:
                    metadata[key] = native_payload[key]
            metadata["recoveredCaptureAt"] = _wa().datetime.now(UTC).isoformat()
            metadata.pop("pauseStartedAtMs", None)
            metadata.pop("pauseStartedAtUtc", None)
            metadata["timelineOffsetMs"] = gap_end_ms
            metadata["timelineStartedAtUtc"] = timeline_started_at_utc
            metadata["livePreview"] = _wa()._meeting_live_preview_metadata(
                current,
                degraded=live_preview_degraded,
                error_code="live_stt_resume_failed",
            )
            async with ownership.setup_lock:
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting recovery committed.",
                    )
                recording, pending_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        self._meeting_store.transition,
                        meeting_id,
                        "recording",
                        error_code=("live_stt_resume_failed" if live_preview_degraded else ""),
                        error_message=(
                            "Live transcription is unavailable. Durable local audio recording continues."
                            if live_preview_degraded
                            else ""
                        ),
                        capture_metadata=metadata,
                    )
                )
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed while Meeting recovery committed.",
                    )
            meeting_claim = _wa()._meeting_audio_claim(self, meeting_id)
            if not await _wa()._mark_meeting_capture_durable_if_owned(self, ownership, meeting_claim):
                raise _MeetingCaptureSetupError(
                    status=503,
                    code="audio_admission_lost",
                    message="Native audio ownership changed before Meeting recovery became durable.",
                )
            if pending_cancel is not None:
                raise pending_cancel
            self.start_meeting_capture_watchdog(meeting_id, str(metadata.get("captureId") or ""))
            await self.broadcast(meeting_state_event(recording))
            if live_preview_degraded:
                for source in ("microphone", "system"):
                    await self.broadcast(meeting_live_status_event(meeting_id, source, "degraded", 0))
            return MeetingCaptureOutcome(
                status=200,
                payload={**recording, "apiVersion": REST_API_VERSION},
            )
        except asyncio.CancelledError:
            await _wa()._cleanup_and_release_meeting_capture_barrier(
                self,
                ownership,
                error_code="meeting_resume_canceled",
                error_message="Meeting resume was interrupted; saved audio remains available.",
            )
            raise
        except _MeetingCaptureSetupError as exc:
            failed = await _wa()._cleanup_and_release_meeting_capture_barrier(
                self,
                ownership,
                error_code=exc.code,
                error_message=exc.message,
            )
            return MeetingCaptureOutcome(
                status=exc.status,
                payload={
                    "message": (failed or {}).get("errorMessage") or exc.message,
                    "meeting": failed,
                    "apiVersion": REST_API_VERSION,
                },
            )
        except Exception as exc:
            _wa().logger.exception("Interrupted Meeting resume failed")
            message = f"Saved meeting audio is intact; capture resume failed ({type(exc).__name__})."
            failed = await _wa()._cleanup_and_release_meeting_capture_barrier(
                self,
                ownership,
                error_code="meeting_resume_failed",
                error_message=message,
            )
            return MeetingCaptureOutcome(
                status=503,
                payload={
                    "message": (failed or {}).get("errorMessage") or message,
                    "meeting": failed,
                    "apiVersion": REST_API_VERSION,
                },
            )

    async def _settle_meeting_capture_command(
        self,
        meeting_id: str,
        *,
        command: str,
        target_state: str,
        deferred_cancellation: list[asyncio.CancelledError] | None = None,
    ) -> MeetingCaptureOutcome:
        try:
            current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
        except MeetingNotFound:
            return MeetingCaptureOutcome(status=404, payload={"message": "Meeting not found"})
        allowed_source_states = {
            "audioMeetingPause": frozenset({"recording"}),
            "audioMeetingStop": frozenset({"recording", "paused"}),
        }
        command_labels = {
            "audioMeetingPause": "pause",
            "audioMeetingStop": "stop",
        }
        current_state = str(current.get("state") or "unknown")
        if current_state not in allowed_source_states.get(command, frozenset()):
            return MeetingCaptureOutcome(
                status=409,
                payload={"message": f"Meeting cannot {command_labels.get(command, 'change')} from {current_state}."},
            )
        meeting_claim = _wa()._meeting_audio_claim(self, meeting_id)
        if meeting_claim is None:
            return MeetingCaptureOutcome(
                status=409,
                payload={"message": "This Meeting does not own native audio capture."},
            )
        raw_metadata = current.get("captureMetadata")
        current_metadata = raw_metadata if isinstance(raw_metadata, dict) else {}

        def restore_watchdog() -> None:
            if current_state == "recording":
                self.start_meeting_capture_watchdog(
                    meeting_id,
                    str(current_metadata.get("captureId") or ""),
                )

        self.stop_meeting_capture_watchdog(meeting_id)
        ipc_command_payload = {
            "meetingId": meeting_id,
            "captureId": current_metadata.get("captureId"),
        }
        registry = _wa()._meeting_capture_ownership_registry(self)
        ownership = registry.get(meeting_id)
        recorder = self._meeting_recorders.get(meeting_id)
        if ownership is None:
            ownership = _MeetingCaptureOwnership(
                failure_state="interrupted",
                meeting_id=meeting_id,
                capture_id=str(current_metadata.get("captureId") or ""),
                native_capture_started=current_state == "recording",
                recorder=recorder,
                live_transcriber=self._meeting_live_transcribers.get(meeting_id),
                resume_prewarm=True,
            )
            ownership.identity_settled.set()
            registry[meeting_id] = ownership

        capture_metadata = dict(current_metadata)
        pending_cancel: asyncio.CancelledError | None = None
        recorder_stop_failure: tuple[str, str] | None = None
        failed: dict[str, Any] | None = None
        updated: dict[str, Any] | None = None

        def finish(outcome: MeetingCaptureOutcome) -> MeetingCaptureOutcome:
            if pending_cancel is None:
                return outcome
            if deferred_cancellation is not None:
                deferred_cancellation.append(pending_cancel)
                return outcome
            raise pending_cancel

        async with ownership.setup_lock:
            if ownership.loss_requested:
                return MeetingCaptureOutcome(
                    status=503,
                    payload={"message": "Native audio ownership changed while Meeting capture was active."},
                )
            prepare_disconnect = getattr(recorder, "prepare_for_expected_disconnect", None)
            cancel_disconnect = getattr(recorder, "cancel_expected_disconnect", None)
            disconnect_prepared = callable(prepare_disconnect)
            if disconnect_prepared:
                prepare_disconnect()
            try:
                response, command_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        _wa().call_shell_ipc,
                        command,
                        ipc_command_payload,
                        timeout_seconds=4.0,
                    )
                )
                pending_cancel = command_cancel
            except Exception as exc:
                if disconnect_prepared and callable(cancel_disconnect):
                    cancel_disconnect()
                restore_watchdog()
                _wa().logger.warning(
                    "Meeting capture command failed before completion: command={} error={}",
                    command,
                    type(exc).__name__,
                )
                return MeetingCaptureOutcome(
                    status=503,
                    payload={"message": "Native Meeting audio control is temporarily unavailable."},
                )
            if not response.get("success"):
                if disconnect_prepared and callable(cancel_disconnect):
                    cancel_disconnect()
                restore_watchdog()
                return finish(
                    MeetingCaptureOutcome(
                        status=503,
                        payload={"message": str(response.get("fallbackReason") or f"{command} failed")},
                    )
                )

            # Both Stop and Pause stop native audio. Retain that boundary if
            # subsequent recorder/provider cleanup turns Pause into a failure;
            # an ordinary paused transition does not persist an end timestamp.
            capture_ended_at = _wa().datetime.now(UTC)
            native_payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
            native_stop = _wa()._meeting_native_stop_snapshot(native_payload)
            if native_stop:
                native_stop_sessions = capture_metadata.get("nativeStopSessions")
                if not isinstance(native_stop_sessions, list):
                    native_stop_sessions = []
                capture_metadata["nativeStopSessions"] = [*native_stop_sessions[-19:], native_stop]
                if isinstance(native_stop.get("aecMetrics"), dict):
                    capture_metadata["aecMetrics"] = native_stop["aecMetrics"]
            ownership.native_capture_started = False
            ownership.capture_id = ""

            if recorder is not None:
                try:
                    persistence, recorder_cancel = await await_with_delayed_cancellation(
                        asyncio.to_thread(recorder.stop, expected_disconnect=True)
                    )
                    pending_cancel = pending_cancel or recorder_cancel
                except Exception as exc:
                    try:
                        snapshot = recorder.snapshot()
                    except Exception:
                        snapshot = {}
                    persistence = snapshot if isinstance(snapshot, dict) else {}
                    recorder_stop_failure = _wa()._meeting_recorder_stop_failure(exc, persistence)
                    _wa().logger.warning(
                        "Meeting capture command recorder stop failed: command={} error={} code={}",
                        command,
                        type(exc).__name__,
                        recorder_stop_failure[0],
                    )
                capture_metadata["persistence"] = persistence
                persistence_sessions = capture_metadata.get("persistenceSessions")
                if not isinstance(persistence_sessions, list):
                    persistence_sessions = []
                capture_metadata["persistenceSessions"] = [*persistence_sessions[-19:], persistence]
                if recorder_stop_failure is None:
                    ownership.recorder = None

            live_transcriber = self._meeting_live_transcribers.pop(meeting_id, None)
            if live_transcriber is not None:
                _ignored, live_cancel = await await_with_delayed_cancellation(live_transcriber.stop())
                pending_cancel = pending_cancel or live_cancel
                live_snapshot = live_transcriber.snapshot()
                _wa()._merge_meeting_live_processing_aggregate(capture_metadata, live_snapshot)
                live_sessions = capture_metadata.get("liveTranscriptionSessions")
                if not isinstance(live_sessions, list):
                    live_sessions = []
                capture_metadata["liveTranscriptionSessions"] = [*live_sessions[-19:], live_snapshot]
            ownership.live_transcriber = None

            if recorder_stop_failure is not None:
                failure_code, failure_message = recorder_stop_failure
                try:
                    failed, transition_cancel = await await_with_delayed_cancellation(
                        asyncio.to_thread(
                            self._meeting_store.transition,
                            meeting_id,
                            "capture_failed",
                            error_code=failure_code,
                            error_message=failure_message,
                            capture_metadata=capture_metadata,
                            capture_ended_at=capture_ended_at,
                        )
                    )
                    pending_cancel = pending_cancel or transition_cancel
                except (InvalidMeetingTransition, MeetingConflict) as exc:
                    return MeetingCaptureOutcome(status=409, payload={"message": str(exc)})
            else:
                if command == "audioMeetingPause":
                    offsets: list[int] = []
                    for source in ("microphone", "mic_clean", "system"):
                        offset, offset_cancel = await await_with_delayed_cancellation(
                            asyncio.to_thread(
                                self._meeting_store.next_audio_offset_ms,
                                meeting_id,
                                source,
                            )
                        )
                        offsets.append(offset)
                        pending_cancel = pending_cancel or offset_cancel
                    capture_metadata["pauseStartedAtMs"] = max(offsets)
                    capture_metadata["pauseStartedAtUtc"] = _wa().datetime.now(UTC).isoformat()
                try:

                    async def persist_capture_end() -> dict[str, Any]:
                        return await asyncio.to_thread(
                            self._meeting_store.transition,
                            meeting_id,
                            target_state,
                            capture_metadata=capture_metadata,
                            capture_ended_at=capture_ended_at,
                        )

                    updated, transition_cancel = await await_with_delayed_cancellation(
                        _wa()._retry_meeting_stop_store_operation(self, persist_capture_end)
                        if command == "audioMeetingStop"
                        else persist_capture_end()
                    )
                    pending_cancel = pending_cancel or transition_cancel
                except (InvalidMeetingTransition, MeetingConflict) as exc:
                    return MeetingCaptureOutcome(status=409, payload={"message": str(exc)})

        if ownership.loss_requested:
            await _wa()._audio_admission_owner(self).note_loss(meeting_claim, reason="superseded")
            return finish(
                MeetingCaptureOutcome(
                    status=503,
                    payload={"message": "Native audio ownership changed while Meeting capture was active."},
                )
            )
        if recorder_stop_failure is None and command == "audioMeetingStop":
            await _wa()._retry_meeting_stop_store_operation(
                self, lambda: _wa()._release_persistent_audio(self, meeting_claim)
            )
            registry.pop(meeting_id, None)
            self._resume_idle_mic_prewarm_after_capture()

        if recorder_stop_failure is not None:
            assert failed is not None
            _failure_code, failure_message = recorder_stop_failure
            _ignored, broadcast_cancel = await await_with_delayed_cancellation(
                self.broadcast(meeting_state_event(failed))
            )
            pending_cancel = pending_cancel or broadcast_cancel
            return finish(
                MeetingCaptureOutcome(
                    status=503,
                    payload={
                        "message": failure_message,
                        "meeting": failed,
                        "apiVersion": REST_API_VERSION,
                    },
                )
            )

        assert updated is not None
        _ignored, broadcast_cancel = await await_with_delayed_cancellation(self.broadcast(meeting_state_event(updated)))
        pending_cancel = pending_cancel or broadcast_cancel
        return finish(
            MeetingCaptureOutcome(
                status=200,
                payload={**updated, "apiVersion": REST_API_VERSION},
            )
        )

    async def start_meeting_live_transcription(
        self,
        meeting: dict[str, Any],
        *,
        timeline_offsets: dict[str, int] | None = None,
    ) -> Any:
        if meeting["liveProvider"] != "soniox":
            raise ValueError(f"Meeting live provider is not supported: {meeting['liveProvider']}")
        api_key = _wa().Config.get_api_key("soniox")
        if not api_key:
            raise ValueError("Soniox API key is missing. Add it in Settings before starting a meeting.")

        async def on_segment(segment: Any) -> None:
            item = {
                "id": segment.id,
                "meetingId": meeting["id"],
                "revision": "live",
                "source": segment.source,
                "providerSegmentId": segment.provider_segment_id,
                "speakerLabel": segment.speaker_label,
                "startMs": segment.start_ms,
                "endMs": segment.end_ms,
                "durationMs": max(0, segment.end_ms - segment.start_ms),
                "text": segment.text,
                "confidence": None,
                "isFinal": segment.is_final,
                "sequence": -1,
                "createdAt": _wa().datetime.now(UTC).isoformat(),
            }
            if segment.is_final:
                item = await asyncio.to_thread(self._meeting_store.append_live_segment, meeting["id"], item)
            await self.broadcast(meeting_segment_event(meeting["id"], item))

        async def on_gap(source: str, reason: str) -> None:
            await self.broadcast(
                meeting_progress_event(meeting["id"], "finalize", 0.0, f"Live {source} preview gap: {reason}")
            )

        async def on_status(source: str, status: str, reconnect_count: int) -> None:
            await self.broadcast(meeting_live_status_event(meeting["id"], source, status, reconnect_count))

        smart_turn_analyzer = None
        if meeting.get("smartTurnEnabled"):
            try:
                smart_turn_analyzer = await asyncio.to_thread(_wa()._lazy_export("create_meeting_smart_turn_analyzer"))
            except Exception as exc:
                _wa().logger.warning(
                    "Meeting Smart Turn V3 unavailable; using provider endpoints: {}", type(exc).__name__
                )

        transcriber = _wa()._lazy_export("MeetingLiveTranscriber")(
            meeting_id=meeting["id"],
            api_key=api_key,
            model=_wa().Config.SONIOX_RT_MODEL,
            language=meeting["language"],
            on_segment=on_segment,
            on_gap=on_gap,
            on_status=on_status,
            timeline_offsets=timeline_offsets,
            smart_turn_analyzer=smart_turn_analyzer,
            realtime_url=soniox_realtime_websocket_url(_wa().Config.SONIOX_REGION),
        )
        try:
            await transcriber.start()
        except BaseException:
            # ``start`` may already own stream tasks before its final await.
            # The caller cannot clean an object it never received, so this
            # boundary must release partial ownership itself.
            try:
                await _wa()._await_cleanup_barrier(transcriber.stop())
            except BaseException:
                _wa().logger.exception("Partially started Meeting live transcription could not be stopped")
            raise
        self._meeting_live_transcribers[meeting["id"]] = transcriber
        return transcriber

    def on_meeting_pcm(
        self,
        meeting_id: str,
        transcriber: Any | None,
        source: str,
        pcm: bytes,
    ) -> None:
        if source == "mic_clean":
            provider_source = "microphone"
        elif source == "system":
            provider_source = "system"
        else:
            # mic_raw is durable recovery/evidence only; never send both raw and clean speech.
            return
        if transcriber is not None:
            transcriber.enqueue_from_thread(provider_source, pcm)
        now = _wa().time.monotonic()
        key = (meeting_id, provider_source)
        if now - self._meeting_last_level_broadcast.get(key, 0.0) < (1.0 / 30.0):
            return
        self._meeting_last_level_broadcast[key] = now
        rms = min(1.0, pcm16le_rms(pcm) / 32768.0)
        self._loop.call_soon_threadsafe(
            self._enqueue_control_broadcast,
            meeting_audio_level_event(meeting_id, provider_source, rms),
        )

    def clear_meeting_audio_level_state(self, meeting_id: str) -> None:
        """Drop per-meeting throttle state when capture ownership ends."""

        level_state = getattr(self, "_meeting_last_level_broadcast", None)
        if not isinstance(level_state, dict):
            return
        level_state.pop((meeting_id, "microphone"), None)
        level_state.pop((meeting_id, "system"), None)

    def on_meeting_checkpoint(self, meeting_id: str, checkpoint: dict[str, Any]) -> None:
        """Forward durable checkpoint metadata from recorder threads."""
        self._loop.call_soon_threadsafe(
            self._enqueue_control_broadcast,
            meeting_checkpoint_event(meeting_id, checkpoint),
        )

    async def _run_meeting_finalization(self, meeting_id: str) -> None:
        from src.summarization import generate_meeting_analysis_text

        async def progress(status: str, amount: float) -> None:
            phase = "analysis" if amount >= 0.8 else "finalize"
            published_amount = max(0.0, min(1.0, float(amount)))
            published_status = str(status)
            try:
                snapshot = await asyncio.to_thread(
                    self._meeting_store.set_processing_progress,
                    meeting_id,
                    phase=phase,
                    progress=published_amount,
                    status=published_status,
                )
            except Exception as exc:
                # Progress durability improves route/remount recovery, but it
                # must never become a new failure mode for the transcript.
                _wa().logger.warning(
                    "Meeting progress checkpoint could not be persisted for {}: {}",
                    meeting_id,
                    type(exc).__name__,
                )
            else:
                if snapshot is None:
                    # The workflow already left this phase.  Do not let a late
                    # callback revive progress in the client after its terminal
                    # state event.
                    return
                published_amount = float(snapshot["progress"])
                published_status = str(snapshot["status"])
            await self.broadcast(
                meeting_progress_event(
                    meeting_id,
                    phase,
                    published_amount,
                    published_status,
                )
            )

        fallback_notice_sent = False
        fallback_notice_lock = asyncio.Lock()

        async def fallback_notice(model: str, reason: str) -> None:
            nonlocal fallback_notice_sent
            async with fallback_notice_lock:
                if fallback_notice_sent:
                    return
                fallback_notice_sent = True
            await progress(_wa()._meeting_analysis_fallback_status(model, reason), 0.82)

        async def generate_analysis_text(
            prompt: str,
            model: str | None = None,
            *,
            max_output_tokens: int = 2048,
        ) -> str:
            return await generate_meeting_analysis_text(
                prompt,
                model,
                max_output_tokens=max_output_tokens,
                on_fallback=fallback_notice,
            )

        finalizer = _wa()._lazy_export("MeetingFinalizer")(
            self._meeting_store,
            _wa().data_dir() / "meetings",
            _wa()._create_scriber_pipeline,
            generate_analysis_text,
            self._speaker_model,
            self._speaker_diarizer,
            getattr(self, "_transcript_artifacts", None),
            provider_http_transport=getattr(self, "_provider_http_transport", None),
        )
        try:
            ready = await finalizer.run(meeting_id, progress)
            detail = await asyncio.to_thread(self._meeting_store.detail, meeting_id)
            persisted = await asyncio.to_thread(_wa().db.get_transcript, meeting_id)
            if persisted is not None:
                # MeetingFinalizer owns the durable compatibility projection.
                # Rebuilding and saving it here used to overwrite its timestamped
                # content with a second, differently formatted transcript.
                record = self._record_from_persisted_data(persisted)
            else:
                # Defensive compatibility fallback for injected/test finalizers.
                segments = detail.get("segments", [])
                transcript_text = "\n\n".join(
                    f"[{int(segment.get('startMs', 0)) // 60000}:"
                    f"{(int(segment.get('startMs', 0)) // 1000) % 60:02d}] "
                    f"{segment.get('speakerLabel') or segment.get('source')}: "
                    f"{segment.get('text', '')}"
                    for segment in segments
                    if str(segment.get("text", "")).strip()
                )
                duration_ms = max((int(segment.get("endMs", 0)) for segment in segments), default=0)
                analysis = next(
                    (
                        output.get("payload", {})
                        for output in detail.get("outputs", [])
                        if output.get("kind") == "analysis"
                    ),
                    {},
                )
                summary = str(analysis.get("executiveSummary", "")) if isinstance(analysis, dict) else ""
                record = TranscriptRecord(
                    id=meeting_id,
                    title=detail["title"],
                    date=_wa()._format_date_label(_wa().datetime.now()),
                    duration=_wa()._format_duration(duration_ms / 1000),
                    status="completed",
                    type="meeting",
                    language=detail["language"],
                    step="Completed",
                    content=transcript_text,
                    created_at=detail["createdAt"],
                    updated_at=detail["updatedAt"],
                    summary=summary,
                    summary_status="completed" if summary else "idle",
                    summary_updated_at=detail["updatedAt"] if summary else "",
                )
                await self._save_transcript_to_db_async(record, require_success=True)
            self._add_to_history(record)
            await self._broadcast_history_updated(record=record, reason="meeting_ready")
            await self.broadcast(meeting_state_event(ready))
            import_job = await asyncio.to_thread(self._meeting_import_store.find_by_meeting_id, meeting_id)
            if import_job is not None and import_job.status == MeetingImportStatus.FINALIZING:
                import_job = await asyncio.to_thread(
                    self._meeting_import_store.transition,
                    import_job.id,
                    MeetingImportStatus.COMPLETED,
                    expected_status=MeetingImportStatus.FINALIZING,
                )
                await self._broadcast_meeting_import(import_job, 1.0, "Meeting import complete")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _wa().logger.exception("Meeting finalization failed")
            current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
            if current["state"] == "ready":
                # Finalizer.run already crossed its durable commit point.  Keep
                # the Meeting ready and enqueue the small import-marker repair.
                try:
                    import_job = await asyncio.to_thread(self._meeting_import_store.find_by_meeting_id, meeting_id)
                    if import_job is not None and import_job.status == MeetingImportStatus.FINALIZING:
                        self.schedule_meeting_import(import_job.id)
                except Exception:
                    _wa().logger.exception("Ready Meeting import repair could not be scheduled")
                return
            failed_state = "analysis_failed" if current["state"] == "analyzing" else "finalization_failed"
            safe_error = redact_text(str(exc) or type(exc).__name__)[:240]
            error_code = type(exc).__name__
            if failed_state == "analysis_failed":
                error_code, safe_error = _wa()._meeting_analysis_failure_details(exc)
            failed = await asyncio.to_thread(
                self._meeting_store.transition,
                meeting_id,
                failed_state,
                error_code=error_code,
                error_message=safe_error,
            )
            await self.broadcast(meeting_state_event(failed))
            import_job = await asyncio.to_thread(self._meeting_import_store.find_by_meeting_id, meeting_id)
            if import_job is not None and import_job.status == MeetingImportStatus.FINALIZING:
                import_job = await asyncio.to_thread(
                    self._meeting_import_store.mark_failed,
                    import_job.id,
                    error_code=error_code,
                    error_message=safe_error,
                )
                await self._broadcast_meeting_import(import_job, 1.0, "Meeting import finalization failed")
