"""Meeting audio capabilities, device tests, capture watchdog, start/pause/stop capture."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC
from typing import Any
from uuid import uuid4

from src.api.meeting_capture_routes import MeetingCaptureOutcome, MeetingStartCommand
from src.api.meeting_readiness_routes import MeetingDeviceTestCommand, MeetingReadinessOutcome
from src.core.rest_contracts import REST_API_VERSION
from src.core.ws_contracts import meeting_live_status_event, meeting_state_event
from src.data.audio_admission_store import AudioAdmissionClaim, AudioAdmissionConflict
from src.data.meeting_store import MeetingConflict, MeetingNotFound
from src.meeting_capture import MeetingDeviceLevelProbe
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.web_api_meeting_helpers import (
    _MeetingCaptureCleanupIncomplete,
    _MeetingCaptureOwnership,
    _MeetingCaptureSetupError,
)


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiMeetingCaptureMixin:
    """Meeting audio capabilities, device tests, capture watchdog, start/pause/stop capture."""

    async def get_meeting_capabilities(self) -> MeetingReadinessOutcome:
        """Return native-capture and long-session readiness without opening devices."""

        long_session_target_seconds = 5 * 60 * 60
        long_session_required_bytes = 6 * 1024 * 1024 * 1024
        capture_bytes_per_second = 16_000 * 2 * 3
        try:
            disk_usage = await asyncio.to_thread(_wa().shutil.disk_usage, _wa().data_dir())
            available_free_bytes: int | None = int(disk_usage.free)
        except OSError, ValueError:
            available_free_bytes = None
        finalization_reserve_bytes = 2 * 1024 * 1024 * 1024
        estimated_capture_seconds = (
            max(0, available_free_bytes - finalization_reserve_bytes) // capture_bytes_per_second
            if available_free_bytes is not None
            else None
        )
        return MeetingReadinessOutcome(
            status=200,
            payload={
                "apiVersion": REST_API_VERSION,
                "platform": "windows" if _wa().os.name == "nt" else "unsupported",
                "shellIpcAvailable": _wa().shell_ipc_available(),
                "nativeMeetingCapture": _wa().shell_ipc_available(),
                "liveMicBusy": bool(self._is_listening or self._is_stopping),
                "activeMeeting": await asyncio.to_thread(self._meeting_store.active),
                "sources": ["microphone", "system"],
                "requiresPermissionConfirmation": False,
                "longSession": {
                    "targetDurationSeconds": long_session_target_seconds,
                    "checkpointIntervalSeconds": 30,
                    "requiredFreeBytes": long_session_required_bytes,
                    "availableFreeBytes": available_free_bytes,
                    "estimatedCaptureSeconds": estimated_capture_seconds,
                    "storageReady": bool(
                        available_free_bytes is not None and available_free_bytes >= long_session_required_bytes
                    ),
                },
            },
        )

    async def list_meeting_audio_devices(self) -> MeetingReadinessOutcome:
        """Return redacted native endpoint choices, with capture-only fallback."""

        grouped: dict[str, list[dict[str, Any]]] = {"capture": [], "render": []}
        shell_available = _wa().shell_ipc_available()
        shell_inventory_available = False
        shell_inventory_present = False
        reason = ""

        if shell_available:
            try:
                response = await asyncio.to_thread(
                    _wa().call_shell_ipc,
                    "audioEndpointInventory",
                    {},
                    timeout_seconds=2.0,
                )
            except Exception as exc:
                reason = "shellIpcRequestFailed"
                _wa().logger.debug(
                    "Meeting audio endpoint inventory request failed; trying redacted "
                    f"PyCAW capture fallback ({type(exc).__name__})"
                )
            else:
                payload = response.get("payload") if isinstance(response, dict) else None
                endpoints = payload.get("endpoints") if isinstance(payload, dict) else None
                grouped = _wa()._group_meeting_audio_endpoints(endpoints)
                shell_inventory_present = bool(grouped["capture"] or grouped["render"])
                shell_inventory_available = bool(
                    isinstance(response, dict)
                    and response.get("success")
                    and isinstance(payload, dict)
                    and payload.get("available")
                )
                if not shell_inventory_available:
                    reason = _wa()._safe_meeting_audio_inventory_reason(
                        response.get("errorCode") if isinstance(response, dict) else None,
                        default="shellInventoryUnavailable",
                    )
                elif not grouped["capture"]:
                    reason = "captureInventoryEmpty"
        else:
            reason = "shellIpcUnavailable"

        fallback_used = False
        if shell_available and not grouped["capture"]:
            try:
                fallback_endpoints = await asyncio.to_thread(_wa().collect_native_capture_endpoint_inventory)
            except Exception as exc:
                _wa().logger.debug(f"Redacted PyCAW meeting capture inventory fallback failed ({type(exc).__name__})")
            else:
                fallback_grouped = _wa()._group_meeting_audio_endpoints(fallback_endpoints)
                if fallback_grouped["capture"]:
                    grouped["capture"] = fallback_grouped["capture"]
                    fallback_used = True

        if fallback_used:
            source = (
                "rust-wasapi+pycaw-fallback"
                if shell_inventory_available or shell_inventory_present
                else "pycaw-fallback"
            )
        elif shell_inventory_available or shell_inventory_present:
            source = "rust-wasapi"
        else:
            source = "unavailable"

        missing_capture = not grouped["capture"]
        missing_render = not grouped["render"]
        if not reason:
            if missing_capture and missing_render:
                reason = "endpointInventoryEmpty"
            elif missing_capture:
                reason = "captureInventoryEmpty"
            elif missing_render:
                reason = "renderInventoryEmpty"

        return MeetingReadinessOutcome(
            status=200,
            payload={
                "apiVersion": REST_API_VERSION,
                "available": bool(shell_available and (grouped["capture"] or grouped["render"])),
                "capture": grouped["capture"],
                "render": grouped["render"],
                "source": source,
                "partial": bool(fallback_used or missing_capture or missing_render or not shell_inventory_available),
                "reason": reason,
            },
        )

    async def run_meeting_device_test(
        self,
        command: MeetingDeviceTestCommand,
    ) -> MeetingReadinessOutcome:
        """Run one ephemeral, privacy-minimal native Meeting audio probe."""

        if not _wa().shell_ipc_available():
            return MeetingReadinessOutcome(
                status=503,
                payload={"message": "Native meeting audio is unavailable."},
            )

        admission_lock = _wa()._audio_admission_lock(self)
        device_test_claim: AudioAdmissionClaim | None = None
        capture_id = ""
        native_capture_started = False
        loss_requested = False
        native_start_settled = asyncio.Event()
        capture_stop_lock = asyncio.Lock()
        probe_stop_lock = asyncio.Lock()
        probe: MeetingDeviceLevelProbe | None = None
        tone_task: asyncio.Task[bool] | None = None
        prewarm_paused = False

        async def stop_native_capture(*, reason: str) -> None:
            nonlocal capture_id, native_capture_started
            async with capture_stop_lock:
                if not native_capture_started:
                    return
                if not capture_id:
                    raise RuntimeError("Native meeting device test started without a capture identifier")
                response = await to_thread_cancellation_barrier(
                    _wa().call_shell_ipc,
                    "audioMeetingStop",
                    {"captureId": capture_id, "reason": reason},
                    timeout_seconds=4.0,
                )
                if not isinstance(response, dict) or response.get("success") is not True:
                    raise RuntimeError("Native meeting device test stop was not confirmed")
                capture_id = ""
                native_capture_started = False

        async def stop_probe() -> dict[str, Any] | None:
            nonlocal probe
            async with probe_stop_lock:
                if probe is None:
                    return None
                levels = await to_thread_cancellation_barrier(probe.stop)
                probe = None
                return levels

        async def settle_device_test_after_loss(
            _claim: AudioAdmissionClaim,
            _reason: str,
        ) -> None:
            nonlocal loss_requested, prewarm_paused
            loss_requested = True
            await native_start_settled.wait()
            await stop_native_capture(reason="audioAdmissionLost")
            await stop_probe()
            async with admission_lock:
                self._meeting_device_test_active = False
            if prewarm_paused:
                self._resume_idle_mic_prewarm_after_capture()
                prewarm_paused = False

        async with admission_lock:
            if (
                getattr(self, "_live_mic_start_in_progress_generation", None) is not None
                or self._is_listening
                or self._is_stopping
            ):
                return MeetingReadinessOutcome(
                    status=409,
                    payload={"message": "Stop Live Mic before testing meeting devices."},
                )
            if await _wa()._active_meeting_audio_conflict(self) is not None:
                return MeetingReadinessOutcome(
                    status=409,
                    payload={"message": "Finish the active meeting before testing devices."},
                )
            if self._meeting_device_test_active:
                return MeetingReadinessOutcome(
                    status=409,
                    payload={"message": "A meeting device test is already running."},
                )
            if bool(getattr(self, "_voice_enrollment_active", False)):
                return MeetingReadinessOutcome(
                    status=409,
                    payload={"message": "Wait for the Voice Library sample to finish."},
                )
            try:
                device_test_claim = await _wa()._claim_persistent_audio(
                    self,
                    owner_kind="device_test",
                    owner_id=f"probe-{uuid4().hex}",
                    heartbeat=True,
                    loss_handler=settle_device_test_after_loss,
                )
            except AudioAdmissionConflict:
                return MeetingReadinessOutcome(
                    status=409,
                    payload={"message": "Another Scriber controller owns native audio capture."},
                )
            self._meeting_device_test_active = True

        try:
            await self._pause_idle_mic_prewarm_for_capture()
            prewarm_paused = True
            if loss_requested:
                raise RuntimeError("Native-audio admission was lost before device-test start")
            response, pending_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(
                    _wa().call_shell_ipc,
                    "audioMeetingStart",
                    {
                        "meetingId": f"device-test-{uuid4().hex}",
                        "microphoneNativeEndpointIdHash": command.microphone_native_endpoint_id_hash,
                        "renderNativeEndpointIdHash": command.render_native_endpoint_id_hash,
                        "aecEnabled": command.aec_enabled,
                    },
                    timeout_seconds=4.0,
                )
            )
            if response.get("success"):
                native_capture_started = True
            payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
            capture_id = str(payload.get("captureId") or "")
            native_start_settled.set()
            if pending_cancel is not None:
                raise pending_cancel
            if loss_requested:
                raise RuntimeError("Native-audio admission was lost during device-test start")
            if not response.get("success"):
                return MeetingReadinessOutcome(
                    status=503,
                    payload={
                        "message": str(response.get("fallbackReason") or "Native meeting device test did not start.")
                    },
                )
            sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
            probe = _wa().MeetingDeviceLevelProbe()
            probe.start(sources)

            async def play_test_tone() -> bool:
                if _wa().os.name != "nt" or not command.play_test_tone:
                    return False
                await asyncio.sleep(0.4)

                def play() -> bool:
                    import io
                    import math
                    import struct
                    import wave
                    import winsound

                    sample_rate = 48_000
                    duration_seconds = 0.55
                    frame_count = int(sample_rate * duration_seconds)
                    pcm = bytearray()
                    for index in range(frame_count):
                        phase = index / sample_rate
                        fade = min(1.0, index / 960, (frame_count - index) / 960)
                        sample = int(32767 * 0.16 * max(0.0, fade) * math.sin(2 * math.pi * 660 * phase))
                        pcm.extend(struct.pack("<h", sample))
                    output = io.BytesIO()
                    with wave.open(output, "wb") as wav:
                        wav.setnchannels(1)
                        wav.setsampwidth(2)
                        wav.setframerate(sample_rate)
                        wav.writeframes(pcm)
                    winsound.PlaySound(
                        output.getvalue(),
                        winsound.SND_MEMORY | winsound.SND_NODEFAULT,
                    )
                    return True

                try:
                    return await asyncio.to_thread(play)
                except Exception as exc:
                    _wa().logger.debug("Meeting device test tone unavailable: {}", type(exc).__name__)
                    return False

            tone_task = asyncio.create_task(play_test_tone())
            await asyncio.sleep(command.duration_ms / 1000.0)
            if loss_requested:
                raise RuntimeError("Native-audio admission was lost during device test")
            test_tone_played = await tone_task
            tone_task = None
            await stop_native_capture(reason="deviceTestComplete")
            levels = await stop_probe()
            assert levels is not None
            return MeetingReadinessOutcome(
                status=200,
                payload={
                    "apiVersion": REST_API_VERSION,
                    "available": True,
                    "durationMs": command.duration_ms,
                    "aecActive": bool(payload.get("aecActive")),
                    "testTonePlayed": test_tone_played,
                    "sources": levels,
                    "audioPersisted": False,
                    "audioSentToProvider": False,
                },
            )
        except TypeError, ValueError:
            return MeetingReadinessOutcome(
                status=400,
                payload={"message": "Invalid meeting device test payload."},
            )
        except Exception as exc:
            _wa().logger.warning("Meeting device test failed: {}", type(exc).__name__)
            return MeetingReadinessOutcome(
                status=503,
                payload={"message": f"Meeting device test failed ({type(exc).__name__})."},
            )
        finally:

            async def settle_device_test_cleanup() -> None:
                nonlocal tone_task, prewarm_paused
                native_start_settled.set()
                if tone_task is not None and not tone_task.done():
                    tone_task.cancel()
                    await asyncio.gather(tone_task, return_exceptions=True)
                native_capture_released = not native_capture_started
                if native_capture_started:
                    try:
                        await stop_native_capture(reason="deviceTestCleanup")
                        native_capture_released = True
                    except Exception as exc:
                        _wa().logger.debug("Meeting device-test cleanup failed: {}", type(exc).__name__)
                await stop_probe()
                if native_capture_released:
                    async with admission_lock:
                        self._meeting_device_test_active = False
                    await _wa()._release_persistent_audio(self, device_test_claim)
                    if prewarm_paused:
                        self._resume_idle_mic_prewarm_after_capture()
                        prewarm_paused = False
                else:
                    _wa().logger.error("Meeting device test retained native-audio ownership after unconfirmed stop")

            await _wa()._await_cleanup_barrier(settle_device_test_cleanup())

    def start_meeting_capture_watchdog(self, meeting_id: str, capture_id: str) -> None:
        self.stop_meeting_capture_watchdog(meeting_id)
        if not capture_id:
            return
        task = self._loop.create_task(
            self._meeting_capture_watchdog(meeting_id, capture_id),
            name=f"meeting-capture-watchdog-{meeting_id[:8]}",
        )
        self._meeting_capture_watchdogs[meeting_id] = task
        task.add_done_callback(
            lambda done, key=meeting_id: (
                self._meeting_capture_watchdogs.pop(key, None)
                if self._meeting_capture_watchdogs.get(key) is done
                else None
            )
        )

    def stop_meeting_capture_watchdog(self, meeting_id: str) -> None:
        task = self._meeting_capture_watchdogs.pop(meeting_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _meeting_capture_watchdog(self, meeting_id: str, capture_id: str) -> None:
        consecutive_status_failures = 0
        try:
            while not self._shutting_down:
                await asyncio.sleep(2.0)
                current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                if current.get("state") != "recording":
                    return
                active_recorder = self._meeting_recorders.get(meeting_id)
                recorder_snapshot = active_recorder.snapshot() if active_recorder is not None else {}
                recorder_errors = {
                    source: str(stats.get("errorCode") or "")
                    for source, stats in recorder_snapshot.items()
                    if isinstance(stats, dict) and stats.get("errorCode")
                }
                if recorder_errors:
                    disk_full = any(code == "disk_full" for code in recorder_errors.values())
                    try:
                        native_status = await asyncio.to_thread(
                            _wa().call_shell_ipc,
                            "audioMeetingStatus",
                            {"meetingId": meeting_id, "captureId": capture_id},
                            timeout_seconds=2.0,
                        )
                    except Exception as exc:
                        native_status = {"payload": {"reason": f"statusUnavailable:{type(exc).__name__}"}}
                    native_payload = (
                        native_status.get("payload") if isinstance(native_status.get("payload"), dict) else {}
                    )
                    native_sidecar = (
                        native_payload.get("sidecar") if isinstance(native_payload.get("sidecar"), dict) else {}
                    )
                    _wa().logger.warning(
                        "Meeting recorder source failure: sources={} native_active={} "
                        "native_reason={} relay_reason={} worker_finished={}",
                        recorder_errors,
                        native_payload.get("active"),
                        native_payload.get("reason"),
                        native_sidecar.get("reason"),
                        native_sidecar.get("workerFinished"),
                    )
                    response = {
                        "success": False,
                        "errorCode": "meeting_storage_full" if disk_full else "meeting_recorder_failed",
                    }
                    payload = {"reason": response["errorCode"]}
                else:
                    try:
                        response = await asyncio.to_thread(
                            _wa().call_shell_ipc,
                            "audioMeetingStatus",
                            {"meetingId": meeting_id, "captureId": capture_id},
                            timeout_seconds=2.0,
                        )
                    except Exception as exc:
                        consecutive_status_failures += 1
                        _wa().logger.warning(
                            "Meeting capture status retry: error={} attempt={}",
                            type(exc).__name__,
                            consecutive_status_failures,
                        )
                        if consecutive_status_failures < 3:
                            continue
                        response = {
                            "success": False,
                            "errorCode": "meeting_capture_status_unavailable",
                        }
                        payload = {"reason": "meeting_capture_status_unavailable"}
                    else:
                        consecutive_status_failures = 0
                        payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
                        if response.get("success") and payload.get("active") is True:
                            continue

                # Status polling stays outside admission, but every destructive
                # recovery step shares the same lane as HTTP pause/stop/resume.
                # Re-read after waiting so a successful user stop cannot be
                # overwritten by a stale watchdog observation.
                async with _wa()._audio_admission_lock(self):
                    current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                    if current.get("state") != "recording":
                        return
                    capture_metadata = current.get("captureMetadata")
                    persisted_capture_id = (
                        str(capture_metadata.get("captureId") or "") if isinstance(capture_metadata, dict) else ""
                    )
                    if persisted_capture_id and persisted_capture_id != capture_id:
                        return

                    failure_code = str(response.get("errorCode") or payload.get("reason") or "meeting_capture_inactive")
                    failure_message = (
                        "The meeting audio drive is full. Recording stopped and completed chunks were preserved."
                        if response.get("errorCode") == "meeting_storage_full"
                        else "A meeting audio source stopped unexpectedly. The durable audio recorded so far was preserved."
                    )
                    meeting_claim = _wa()._meeting_audio_claim(self, meeting_id)
                    registry = _wa()._meeting_capture_ownership_registry(self)
                    ownership = registry.get(meeting_id)
                    if ownership is None:
                        ownership = _MeetingCaptureOwnership(
                            failure_state="capture_failed",
                            meeting_id=meeting_id,
                            capture_id=capture_id,
                            native_capture_started=True,
                            recorder=self._meeting_recorders.get(meeting_id),
                            live_transcriber=self._meeting_live_transcribers.get(meeting_id),
                            resume_prewarm=True,
                        )
                        ownership.identity_settled.set()
                        registry[meeting_id] = ownership
                    ownership.failure_state = "capture_failed"

                    async def settle_failed_capture(
                        ownership: _MeetingCaptureOwnership,
                        failure_code: str,
                        failure_message: str,
                        meeting_claim: AudioAdmissionClaim | None,
                        registry: dict[str, _MeetingCaptureOwnership],
                    ) -> None:
                        async with ownership.setup_lock:
                            await _wa()._cleanup_meeting_capture_ownership(
                                self,
                                ownership,
                                error_code=failure_code,
                                error_message=failure_message,
                            )
                        if meeting_claim is not None:
                            await _wa()._release_persistent_audio(self, meeting_claim)
                        if registry.get(meeting_id) is ownership:
                            registry.pop(meeting_id, None)

                    try:
                        # Capture cleanup stops this registered watchdog. Keep
                        # lease release and ownership removal in the same
                        # barrier, or that cancellation strands a failed
                        # Meeting's renewing claim and blocks future Live Mic.
                        await _wa()._await_cleanup_barrier(
                            settle_failed_capture(
                                ownership,
                                failure_code,
                                failure_message,
                                meeting_claim,
                                registry,
                            )
                        )
                    except _MeetingCaptureCleanupIncomplete as exc:
                        _wa().logger.error(
                            "Meeting capture watchdog retained native-audio ownership: {}",
                            type(exc).__name__,
                        )
                        return
                    return
        except asyncio.CancelledError:
            raise
        except MeetingNotFound:
            return
        except Exception as exc:
            _wa().logger.warning("Meeting capture watchdog failed for {}: {}", meeting_id, type(exc).__name__)

    async def start_meeting_capture(
        self,
        command: MeetingStartCommand,
    ) -> MeetingCaptureOutcome:
        """Start one native Meeting capture behind the route-owned command seam."""

        request_started = _wa().time.perf_counter()
        requested_voice_library = command.voice_library_enabled
        if requested_voice_library and not _wa().Config.VOICEPRINT_LIBRARY_OPT_IN:
            return MeetingCaptureOutcome(
                status=409,
                payload={"message": "Voice Library requires the explicit biometric-processing opt-in in Settings."},
            )
        if requested_voice_library and not self._speaker_model.status()["installed"]:
            return MeetingCaptureOutcome(
                status=409,
                payload={"message": "Install the optional WeSpeaker model before enabling Voice Library."},
            )

        # Resolve only against the token-protected local Graph cache. Participant
        # details sent by a WebView are never trusted. The snapshot is frozen now
        # so a concurrent calendar refresh cannot silently change recipients.
        explicit_calendar_selection = command.calendar_event_selected
        selected_calendar_event: dict[str, Any] | None = None
        outlook_calendar = getattr(self, "_outlook_calendar", None)
        if explicit_calendar_selection:
            selected_event_id = command.calendar_event_id
            if selected_event_id:
                selected_calendar_event = (
                    await asyncio.to_thread(outlook_calendar.event_snapshot, selected_event_id)
                    if outlook_calendar is not None
                    else None
                )
                if selected_calendar_event is None:
                    return MeetingCaptureOutcome(
                        status=409,
                        payload={
                            "message": (
                                "The selected Outlook event is no longer available. "
                                "Refresh the calendar and choose it again."
                            )
                        },
                    )
        elif outlook_calendar is not None:
            selected_calendar_event = await asyncio.to_thread(outlook_calendar.current_event)
        create_request = command.create_request(
            calendar_title=str((selected_calendar_event or {}).get("subject") or "")
        )

        meeting_claim: AudioAdmissionClaim | None = None
        ownership = _MeetingCaptureOwnership(failure_state="capture_failed")
        meeting_loss_handler = _wa()._meeting_audio_loss_handler(self, ownership)

        async def start_claimed() -> MeetingCaptureOutcome:
            nonlocal meeting_claim
            try:
                meeting, pending_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(self._meeting_store.create, create_request)
                )
            except MeetingConflict as exc:
                ownership.identity_settled.set()
                await _wa()._release_persistent_audio(self, meeting_claim)
                return MeetingCaptureOutcome(status=409, payload={"message": str(exc)})
            except BaseException:
                ownership.identity_settled.set()
                raise
            try:
                ownership.meeting_id = str(meeting["id"])
                _wa()._meeting_capture_ownership_registry(self)[ownership.meeting_id] = ownership
                ownership.identity_settled.set()
                if meeting_claim is not None:
                    meeting_claim = await _wa()._transfer_persistent_audio_claim(
                        self,
                        meeting_claim,
                        owner_id=ownership.meeting_id,
                    )
                ownership.resume_prewarm = True
                if pending_cancel is not None:
                    raise pending_cancel

                ipc_payload = command.native_payload(meeting_id=str(meeting["id"]))
                async with ownership.setup_lock:
                    if ownership.loss_requested:
                        raise _MeetingCaptureSetupError(
                            status=503,
                            code="audio_admission_lost",
                            message="Native audio ownership changed before Meeting capture started.",
                        )
                    await self._pause_idle_mic_prewarm_for_capture()
                    response, pending_cancel = await await_with_delayed_cancellation(
                        asyncio.to_thread(
                            _wa().call_shell_ipc,
                            "audioMeetingStart",
                            ipc_payload,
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
                        message="Native audio ownership changed during Meeting capture start.",
                    )
                if not response.get("success"):
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code=str(response.get("errorCode") or "native_capture_unavailable"),
                        message=str(response.get("fallbackReason") or "Native meeting capture did not start."),
                    )

                ownership.capture_id, native_sources = _wa()._validated_meeting_native_capture_payload(native_payload)
                live_preview_ref: dict[str, Any] = {"transcriber": None}
                async with ownership.setup_lock:
                    if ownership.loss_requested:
                        raise _MeetingCaptureSetupError(
                            status=503,
                            code="audio_admission_lost",
                            message="Native audio ownership changed before Meeting persistence started.",
                        )
                    recorder = _wa().MeetingAudioRecorder(
                        meeting["id"],
                        _wa().data_dir() / "meetings",
                        self._meeting_store,
                        sample_rate=int(native_payload.get("sampleRate") or 16_000),
                        on_pcm=lambda source, pcm, _header: self.on_meeting_pcm(
                            meeting["id"],
                            live_preview_ref["transcriber"],
                            source,
                            pcm,
                        ),
                        on_checkpoint=lambda checkpoint: self.on_meeting_checkpoint(meeting["id"], checkpoint),
                    )
                    ownership.recorder = recorder
                    try:
                        recorder.start(native_sources)
                    except Exception as exc:
                        raise _MeetingCaptureSetupError(
                            status=503,
                            code="frame_recorder_start_failed",
                            message=f"Meeting audio persistence could not start ({type(exc).__name__}).",
                        ) from exc
                    self._meeting_recorders[meeting["id"]] = recorder
                if ownership.loss_requested:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed after Meeting persistence started.",
                    )
                timeline_started_at_utc = _wa().datetime.now(UTC).isoformat()

                # Durable local capture is authoritative. Live transcription is
                # best-effort and never gates audio already being persisted.
                live_preview, live_preview_degraded = await _wa()._start_meeting_live_preview_best_effort(
                    self,
                    meeting,
                )
                if not await _wa()._adopt_meeting_live_preview(self, ownership, live_preview):
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed during Meeting preview setup.",
                    )
                live_preview_ref["transcriber"] = live_preview

                capture_metadata = {
                    key: native_payload[key]
                    for key in (
                        "captureId",
                        "sampleRate",
                        "frameDurationMs",
                        "aecActive",
                        "aecRequested",
                    )
                    if key in native_payload
                }
                capture_metadata["sources"] = [
                    str(item.get("source")) for item in native_sources if isinstance(item, dict) and item.get("source")
                ]
                capture_metadata["timelineOffsetMs"] = 0
                capture_metadata["timelineStartedAtUtc"] = timeline_started_at_utc
                capture_metadata["livePreview"] = _wa()._meeting_live_preview_metadata(
                    meeting,
                    degraded=live_preview_degraded,
                    error_code="live_stt_start_failed",
                )
                capture_metadata["captureStartLatencyMs"] = round(
                    (_wa().time.perf_counter() - request_started) * 1000.0, 1
                )
                if selected_calendar_event:
                    capture_metadata["calendarEvent"] = selected_calendar_event
                capture_metadata["calendarEventSelection"] = (
                    "explicit"
                    if explicit_calendar_selection and selected_calendar_event
                    else "none"
                    if explicit_calendar_selection
                    else "automatic"
                    if selected_calendar_event
                    else "unavailable"
                )
                capture_metadata["deviceSelection"] = command.device_selection()
                async with ownership.setup_lock:
                    if ownership.loss_requested:
                        raise _MeetingCaptureSetupError(
                            status=503,
                            code="audio_admission_lost",
                            message="Native audio ownership changed before Meeting capture committed.",
                        )
                    recording, pending_cancel = await await_with_delayed_cancellation(
                        asyncio.to_thread(
                            self._meeting_store.transition,
                            meeting["id"],
                            "recording",
                            error_code=("live_stt_start_failed" if live_preview_degraded else ""),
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
                            message="Native audio ownership changed while Meeting capture committed.",
                        )
                if not await _wa()._mark_meeting_capture_durable_if_owned(self, ownership, meeting_claim):
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="audio_admission_lost",
                        message="Native audio ownership changed before Meeting capture became durable.",
                    )
                ownership.failure_state = "interrupted"
                if pending_cancel is not None:
                    raise pending_cancel
                self.start_meeting_capture_watchdog(
                    meeting["id"],
                    str(capture_metadata.get("captureId") or ""),
                )
                await self.broadcast(meeting_state_event(recording))
                if live_preview_degraded:
                    for source in ("microphone", "system"):
                        await self.broadcast(meeting_live_status_event(meeting["id"], source, "degraded", 0))
                return MeetingCaptureOutcome(
                    status=201,
                    payload={**recording, "apiVersion": REST_API_VERSION},
                )
            except asyncio.CancelledError:
                await _wa()._cleanup_and_release_meeting_capture_barrier(
                    self,
                    ownership,
                    error_code="meeting_start_canceled",
                    error_message="Meeting start was interrupted; completed audio chunks were preserved.",
                    claim=meeting_claim,
                )
                raise
            except _MeetingCaptureSetupError as exc:
                failed = await _wa()._cleanup_and_release_meeting_capture_barrier(
                    self,
                    ownership,
                    error_code=exc.code,
                    error_message=exc.message,
                    claim=meeting_claim,
                )
                meeting_payload = failed or {
                    "id": ownership.meeting_id,
                    "state": "capture_failed",
                    "errorCode": exc.code,
                    "errorMessage": exc.message,
                }
                return MeetingCaptureOutcome(
                    status=exc.status,
                    payload={
                        "message": meeting_payload.get("errorMessage") or exc.message,
                        "meeting": meeting_payload,
                        "apiVersion": REST_API_VERSION,
                    },
                )
            except Exception as exc:
                _wa().logger.exception("Meeting capture setup failed")
                message = (
                    f"Meeting capture could not start ({type(exc).__name__}); completed audio chunks were preserved."
                )
                failed = await _wa()._cleanup_and_release_meeting_capture_barrier(
                    self,
                    ownership,
                    error_code="meeting_start_failed",
                    error_message=message,
                    claim=meeting_claim,
                )
                return MeetingCaptureOutcome(
                    status=503,
                    payload={
                        "message": (failed or {}).get("errorMessage") or message,
                        "meeting": failed,
                        "apiVersion": REST_API_VERSION,
                    },
                )

        async with _wa()._audio_admission_lock(self):
            if self._is_listening or self._is_stopping:
                return MeetingCaptureOutcome(
                    status=409, payload={"message": "Stop Live Mic before starting a meeting."}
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
            if await _wa()._active_meeting_audio_conflict(self) is not None:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Finish the active meeting before starting another one."},
                )
            try:
                meeting_claim = await _wa()._claim_persistent_audio(
                    self,
                    owner_kind="meeting",
                    owner_id=f"pending-{uuid4().hex}",
                    loss_handler=meeting_loss_handler,
                )
            except AudioAdmissionConflict:
                return MeetingCaptureOutcome(
                    status=409,
                    payload={"message": "Another Scriber controller owns native audio capture."},
                )
            return await start_claimed()

    async def pause_meeting_capture(self, meeting_id: str) -> MeetingCaptureOutcome:
        async with _wa()._audio_admission_lock(self):
            return await _wa().ScriberWebController._settle_meeting_capture_command(
                self,
                meeting_id,
                command="audioMeetingPause",
                target_state="paused",
            )

    async def stop_meeting_capture(self, meeting_id: str) -> MeetingCaptureOutcome:
        start_gate = asyncio.Event()
        if not self.schedule_meeting_finalization(meeting_id, start_gate=start_gate):
            return MeetingCaptureOutcome(
                status=503,
                payload={"message": "Meeting finalization could not be reserved."},
            )

        tasks = getattr(self, "_meeting_tasks", {})
        reserved_task = tasks.get(meeting_id) if isinstance(tasks, dict) else None

        async def settle_stop() -> MeetingCaptureOutcome:
            try:
                async with _wa()._audio_admission_lock(self):
                    outcome = await _wa().ScriberWebController._settle_meeting_capture_command(
                        self,
                        meeting_id,
                        command="audioMeetingStop",
                        target_state="stopping",
                    )
                if outcome.status >= 400:
                    return outcome
                finalizing = await _wa()._retry_meeting_stop_store_operation(
                    self, lambda: asyncio.to_thread(self._meeting_store.transition, meeting_id, "finalizing")
                )
                self._meeting_recorders.pop(meeting_id, None)
                clear_level_state = getattr(self, "clear_meeting_audio_level_state", None)
                if callable(clear_level_state):
                    clear_level_state(meeting_id)
                start_gate.set()
                await self.broadcast(meeting_state_event(finalizing))
                return MeetingCaptureOutcome(status=202, payload={**finalizing, "apiVersion": REST_API_VERSION})
            except Exception:
                _wa().logger.exception("Meeting stop settlement failed; native ownership remains authoritative")
                try:
                    current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                    if current.get("state") == "stopping":
                        failed = await _wa()._retry_meeting_stop_store_operation(
                            self,
                            lambda: asyncio.to_thread(
                                self._meeting_store.transition,
                                meeting_id,
                                "finalization_failed",
                                error_code="meeting_stop_settlement_failed",
                                error_message="Meeting stop could not finish. Saved audio remains available for retry.",
                            ),
                        )
                        await self.broadcast(meeting_state_event(failed))
                except Exception:
                    _wa().logger.exception("Meeting stop failure state unavailable; claim retained for recovery")
                return MeetingCaptureOutcome(
                    status=503,
                    payload={"message": "Meeting stop could not finish. Saved audio remains available for retry."},
                )
            finally:
                if not start_gate.is_set() and reserved_task is not None:
                    reserved_task.cancel()
                    await asyncio.gather(reserved_task, return_exceptions=True)

        # The complete native/local/store settlement has an owner even after an
        # HTTP timeout. Request cancellation waits for that same settlement.
        async def supervised_settlement() -> MeetingCaptureOutcome:
            return await _wa()._await_cleanup_barrier(settle_stop())

        worker = self._detached_task_supervisor.spawn(supervised_settlement(), name=f"meeting-stop-{meeting_id[:8]}")
        if worker is None:
            if reserved_task is not None:
                reserved_task.cancel()
                await asyncio.gather(reserved_task, return_exceptions=True)
            return MeetingCaptureOutcome(status=503, payload={"message": "Meeting stop could not be scheduled."})
        try:
            done, _ = await asyncio.wait({worker}, timeout=_wa()._MEETING_STOP_RESPONSE_TIMEOUT_SECONDS)
        except asyncio.CancelledError as initial_cancel:
            try:
                _, repeated_cancel = await await_with_delayed_cancellation(worker)
            except Exception:
                raise initial_cancel from None
            raise repeated_cancel or initial_cancel from None
        if worker in done:
            return worker.result()
        return MeetingCaptureOutcome(
            status=503,
            payload={"message": "Meeting stop is waiting for local storage and will finish automatically."},
        )
