from __future__ import annotations

import hashlib
import math
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from importlib import import_module
from typing import Any

from loguru import logger

from src.audio_devices import (
    InputDeviceInventory,
    build_input_endpoint_mappings,
    capture_endpoint_inventory,
    collect_native_capture_endpoint_inventory,
    match_input_endpoint,
    match_native_endpoint_by_label,
    normalize_device_name,
    resolve_input_microphone_device,
    sounddevice_available,
)
from src.config import Config
from src.runtime.audio_frame_pipe import AUDIO_FRAME_HEADER_LEN, AUDIO_FRAME_VERSION
from src.runtime.shell_ipc import LIVE_MIC_START_TIMEOUT_SECONDS, call_shell_ipc

_WEBCAM_MIC = re.compile(r"\b(?:insta360\s+link\w*|web[ -]?cam(?:era)?|usb[ -]?(?:camera|kamera))\b", re.I)

HAS_SOUNDDEVICE = sounddevice_available()
sd: Any | None = None
_SOUNDDEVICE_IMPORT_LOCK = threading.Lock()
_SOUNDDEVICE_IMPORT_ATTEMPTED = False


def _load_sounddevice_once() -> Any | None:
    global HAS_SOUNDDEVICE, _SOUNDDEVICE_IMPORT_ATTEMPTED, sd

    if sd is None and HAS_SOUNDDEVICE:
        with _SOUNDDEVICE_IMPORT_LOCK:
            if sd is None and not _SOUNDDEVICE_IMPORT_ATTEMPTED:
                _SOUNDDEVICE_IMPORT_ATTEMPTED = True
                try:
                    sd = import_module("sounddevice")
                except Exception:
                    HAS_SOUNDDEVICE = False
    return sd if HAS_SOUNDDEVICE else None


_PREWARM_RECENT_EVENT_LIMIT = 40
_SECRET_KEY_FRAGMENTS = (
    "token",
    "secret",
    "authorization",
    "api_key",
    "apikey",
    "bearer",
)
_RAW_IDENTIFIER_KEYS = {
    "endpointid",
    "framepipe",
    "pipename",
    "prewarmid",
    "prewarm_id",
    "streamid",
    "stream_id",
}
_TRANSIENT_HEALTH_STATUS_ERRORS = {
    "audioPrewarmStatusException",
    "transportError",
    "unavailable",
}


def _hash_diagnostic_hint(value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


def _bounded_diagnostic_text(value: object, *, limit: int = 240) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "..."


def _sanitize_event_value(key: str, value: object, *, depth: int = 0) -> object:
    key_text = str(key or "")
    normalized_key = key_text.replace("-", "_").lower()
    if any(fragment in normalized_key for fragment in _SECRET_KEY_FRAGMENTS):
        return "[REDACTED]"
    if normalized_key in _RAW_IDENTIFIER_KEYS and not normalized_key.endswith("hash"):
        return _hash_diagnostic_hint(str(value or ""))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict):
        if depth >= 2:
            return "[OBJECT]"
        return {
            _bounded_diagnostic_text(k, limit=80): _sanitize_event_value(
                str(k),
                v,
                depth=depth + 1,
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        if depth >= 2:
            return "[LIST]"
        return [_sanitize_event_value(key_text, item, depth=depth + 1) for item in list(value)[:8]]
    return _bounded_diagnostic_text(value)


def _append_prewarm_event(
    events: deque[dict[str, Any]],
    event: str,
    reason: str = "",
    **fields: object,
) -> None:
    entry: dict[str, Any] = {
        "event": _bounded_diagnostic_text(event, limit=96),
        "reason": _bounded_diagnostic_text(reason, limit=160),
        "_at": time.monotonic(),
    }
    for key, value in fields.items():
        if value is None:
            continue
        entry[_bounded_diagnostic_text(key, limit=80)] = _sanitize_event_value(key, value)
    events.append(entry)


def _snapshot_prewarm_events(events: deque[dict[str, Any]]) -> list[dict[str, Any]]:
    now = time.monotonic()
    snapshot: list[dict[str, Any]] = []
    for entry in events:
        event = {key: value for key, value in entry.items() if key != "_at"}
        at = entry.get("_at")
        if isinstance(at, (int, float)):
            event["ageSeconds"] = round(max(0.0, now - float(at)), 3)
        snapshot.append(event)
    return snapshot


class RustAudioPrewarmManager:
    """Owns the opt-in Rust audio idle prewarm session.

    It keeps a Rust sidecar prewarm session alive and hands its prewarmId to
    the next Rust capture so the sidecar can adopt buffered PCM frames locally.
    """

    engine = "rust-wasapi"

    def __init__(self, *, shell_call=None) -> None:
        self._lock = threading.RLock()
        self._shell_call = shell_call or call_shell_ipc
        self._start_in_progress = False
        self._start_settled = threading.Event()
        self._start_settled.set()
        self._route_restart_lock = threading.Lock()
        self._route_restart_in_progress = False
        self._start_generation = 0
        self._route_restart_cancel_generation = 0
        self._prewarm_id = ""
        self._pending_stop_prewarm_id = ""
        self._prewarm_payload: dict[str, Any] = {}
        self._stream_signature: dict[str, Any] = {}
        self._last_committed_prewarm_payload: dict[str, Any] = {}
        self._last_committed_stream_signature: dict[str, Any] = {}
        self._route_generation = 0
        self._available_inputs: set[str] = set()
        self._default_input = ""
        self._resolved_webcam_route: tuple[str, str] | None = None
        # Set while a prewarm buffers a dictation that has already been requested.
        self._recording_prebuffer = False
        self._temporary_idle_prewarm = False
        self._paused_for_active_capture = False
        self._meeting_capture_reserved = False
        # A webcam's idle client that stays open for the whole Meeting.
        self._meeting_held_prewarm_id = ""
        self._held_route_stale = False
        self._paused_for_device_refresh = False
        self._device_refresh_generation = 0
        self._active_capture_attached = False
        self._pending_adoption_prewarm_id = ""
        self._last_error = ""
        self._last_error_log_at = 0.0
        self._last_transition = ""
        self._last_transition_reason = ""
        self._last_transition_at = 0.0
        self._stream_started_at = 0.0
        self._stream_start_count = 0
        self._stream_close_count = 0
        self._health_restart_count = 0
        self._device_refresh_pause_count = 0
        self._device_refresh_resume_count = 0
        self._active_capture_pause_count = 0
        self._active_capture_resume_count = 0
        self._active_capture_resume_ready_count = 0
        self._active_capture_resume_failed_count = 0
        self._adoption_count = 0
        self._adoption_commit_count = 0
        self._adoption_rollback_count = 0
        self._adoption_device_identity_rejection_count = 0
        self._last_adoption_rejection_reason = ""
        self._last_adopted_prewarm_id_hash: str | None = None
        self._last_active_capture_detach_at = 0.0
        self._last_active_capture_resume_attempt_at = 0.0
        self._pending_active_capture_resume_attempt_at = 0.0
        self._last_active_capture_resume_gap_ms: float | None = None
        self._last_active_capture_stop_to_ready_ms: float | None = None
        self._max_active_capture_stop_to_ready_ms: float | None = None
        self._last_stop_payload: dict[str, Any] = {}
        self._last_status_payload: dict[str, Any] = {}
        self._last_start_attempt_at = 0.0
        self._last_start_duration_ms: float | None = None
        self._last_start_response_ms: float | None = None
        self._last_start_success = False
        self._last_stop_at = 0.0
        self._last_stop_reason = ""
        self._last_stop_response_ms: float | None = None
        self._last_stop_success = False
        self._last_stop_error = ""
        self._last_health_check_at = 0.0
        self._last_health_check_reason = ""
        self._last_health_check_active: bool | None = None
        self._last_health_response_ms: float | None = None
        self._last_health_error = ""
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=_PREWARM_RECENT_EVENT_LIMIT)

    def update_input_devices(self, devices: list[dict[str, str]]) -> None:
        """Use DeviceMonitor's existing snapshot, without opening any endpoint."""
        inputs = set()
        default = ""
        for item in devices:
            name = normalize_device_name(item.get("deviceId", ""))
            if not name or name == "default":
                continue
            inputs.add(name)
            if item.get("label", "").endswith(" (Default)"):
                default = name
        with self._lock:
            self._available_inputs = inputs
            self._default_input = default
            self._resolved_webcam_route = None

    @property
    def webcam_mic(self) -> bool:
        """Combined devices require explicit Always On for idle capture."""
        with self._lock:
            if self._resolved_webcam_route == (Config.MIC_DEVICE, Config.FAVORITE_MIC):
                return True
            for name in (Config.FAVORITE_MIC, Config.MIC_DEVICE):
                normalized = normalize_device_name(name)
                if normalized in {"", "default", "none"}:
                    continue
                if normalized in self._available_inputs:
                    return bool(_WEBCAM_MIC.search(normalized))
            return bool(_WEBCAM_MIC.search(self._default_input))

    @property
    def is_active(self) -> bool:
        with self._lock:
            return bool(self._prewarm_id or self._pending_stop_prewarm_id)

    @property
    def start_pending(self) -> bool:
        """A native idle start may own an input before returning its lease."""
        return not self._start_settled.is_set()

    @property
    def requires_capture_cleanup(self) -> bool:
        """A recording-only buffer and a retiring producer cannot become idle."""
        with self._lock:
            return bool(self._pending_stop_prewarm_id or (self._recording_prebuffer and self._prewarm_id))

    def idle_work_guard(self, current: Callable[[], bool], *, expiring: bool = False) -> Callable[[], bool]:
        """Bind deferred idle work to the controller request and, for expiry, its lease.

        Call the returned check under the state lock immediately before each
        mutation. The native IPC itself must stay outside the lock.
        """
        with self._lock:
            generation, lease = self._start_generation, self._prewarm_id

        def allowed() -> bool:
            if not current() or self._active_capture_attached or self._recording_prebuffer:
                return False
            return not expiring or (
                not Config.MIC_ALWAYS_ON
                and self._start_generation == generation
                and (not lease or self._prewarm_id == lease)
                and (self._temporary_idle_prewarm or self._start_in_progress)
            )

        return allowed

    @property
    def capture_pause_settled(self) -> bool:
        """A pending native stop still needs the idle watchdog's retry."""
        with self._lock:
            if self._holds_meeting_prewarm_locked():
                return True
            return self._paused_for_active_capture and not (
                self._prewarm_id
                or self._pending_stop_prewarm_id
                or self._start_in_progress
                or self._active_capture_attached
            )

    def _holds_meeting_prewarm_locked(self) -> bool:
        return bool(self._meeting_held_prewarm_id and self._meeting_held_prewarm_id == self._prewarm_id)

    def diagnostic_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "configured": bool(Config.MIC_ALWAYS_ON),
                "webcamMic": self.webcam_mic,
                "engine": self.engine,
                "active": bool(self._prewarm_id),
                "temporaryIdlePrewarm": bool(self._temporary_idle_prewarm),
                "hasStream": bool(self._prewarm_id),
                "prewarmIdHash": _hash_diagnostic_hint(self._prewarm_id),
                "activeCaptureAttached": self._active_capture_attached,
                "adoptionPending": bool(self._pending_adoption_prewarm_id),
                "pendingAdoptionPrewarmIdHash": _hash_diagnostic_hint(self._pending_adoption_prewarm_id),
                "pausedForActiveCapture": self._paused_for_active_capture,
                "pausedForDeviceRefresh": self._paused_for_device_refresh,
                "streamStartedAgoSeconds": (
                    round(time.monotonic() - self._stream_started_at, 3) if self._stream_started_at > 0 else None
                ),
                "streamStartCount": self._stream_start_count,
                "streamCloseCount": self._stream_close_count,
                "healthRestartCount": self._health_restart_count,
                "deviceRefreshPauseCount": self._device_refresh_pause_count,
                "deviceRefreshResumeCount": self._device_refresh_resume_count,
                "activeCapturePauseCount": self._active_capture_pause_count,
                "activeCaptureResumeCount": self._active_capture_resume_count,
                "activeCaptureResumeReadyCount": self._active_capture_resume_ready_count,
                "activeCaptureResumeFailedCount": self._active_capture_resume_failed_count,
                "lastActiveCaptureResumeGapMs": self._last_active_capture_resume_gap_ms,
                "lastActiveCaptureStopToReadyMs": self._last_active_capture_stop_to_ready_ms,
                "maxActiveCaptureStopToReadyMs": self._max_active_capture_stop_to_ready_ms,
                "adoptionCount": self._adoption_count,
                "adoptionCommitCount": self._adoption_commit_count,
                "adoptionRollbackCount": self._adoption_rollback_count,
                "adoptionDeviceIdentityRejectionCount": (self._adoption_device_identity_rejection_count),
                "lastAdoptionRejectionReason": self._last_adoption_rejection_reason,
                "lastAdoptedPrewarmIdHash": self._last_adopted_prewarm_id_hash,
                "lastActiveCaptureDetachAgoSeconds": (
                    round(time.monotonic() - self._last_active_capture_detach_at, 3)
                    if self._last_active_capture_detach_at > 0
                    else None
                ),
                "lastActiveCaptureResumeAttemptAgoSeconds": (
                    round(time.monotonic() - self._last_active_capture_resume_attempt_at, 3)
                    if self._last_active_capture_resume_attempt_at > 0
                    else None
                ),
                "lastError": self._last_error,
                "lastStartAttemptAgoSeconds": (
                    round(time.monotonic() - self._last_start_attempt_at, 3)
                    if self._last_start_attempt_at > 0
                    else None
                ),
                "lastStartDurationMs": self._last_start_duration_ms,
                "lastStartResponseMs": self._last_start_response_ms,
                "lastStartSuccess": self._last_start_success,
                "startInProgress": self._start_in_progress,
                "routeRestartInProgress": self._route_restart_in_progress,
                "stopPending": bool(self._pending_stop_prewarm_id),
                "heldForMeeting": self._holds_meeting_prewarm_locked(),
                "lastStopAgoSeconds": (
                    round(time.monotonic() - self._last_stop_at, 3) if self._last_stop_at > 0 else None
                ),
                "lastStopReason": self._last_stop_reason,
                "lastStopResponseMs": self._last_stop_response_ms,
                "lastStopSuccess": self._last_stop_success,
                "lastStopError": self._last_stop_error,
                "lastHealthCheckAgoSeconds": (
                    round(time.monotonic() - self._last_health_check_at, 3) if self._last_health_check_at > 0 else None
                ),
                "lastHealthCheckReason": self._last_health_check_reason,
                "lastHealthCheckActive": self._last_health_check_active,
                "lastHealthResponseMs": self._last_health_response_ms,
                "lastHealthError": self._last_health_error,
                "lastTransition": self._last_transition,
                "lastTransitionReason": self._last_transition_reason,
                "lastTransitionAgoSeconds": (
                    round(time.monotonic() - self._last_transition_at, 3) if self._last_transition_at > 0 else None
                ),
                "signature": dict(self._stream_signature),
                "lastStop": self._redacted_stop_payload_locked(),
                "lastStatus": self._redacted_status_payload_locked(),
                "start": self._redacted_start_payload_locked(),
                "recentEvents": _snapshot_prewarm_events(self._recent_events),
            }

    def _record_transition_locked(self, transition: str, reason: str = "") -> None:
        self._last_transition = transition
        self._last_transition_reason = reason
        self._last_transition_at = time.monotonic()

    def _record_event_locked(self, event: str, reason: str = "", **fields: object) -> None:
        _append_prewarm_event(self._recent_events, event, reason, **fields)

    def _redacted_start_payload_locked(self) -> dict[str, Any]:
        payload = dict(self._prewarm_payload)
        if "prewarmId" in payload:
            payload["prewarmIdHash"] = _hash_diagnostic_hint(str(payload.pop("prewarmId") or ""))
        sidecar_payload = payload.get("sidecarPayload")
        if isinstance(sidecar_payload, dict) and "prewarmId" in sidecar_payload:
            sidecar_payload = dict(sidecar_payload)
            sidecar_payload["prewarmIdHash"] = _hash_diagnostic_hint(str(sidecar_payload.pop("prewarmId") or ""))
            payload["sidecarPayload"] = sidecar_payload
        return payload

    def _redacted_stop_payload_locked(self) -> dict[str, Any]:
        payload = dict(self._last_stop_payload)
        if "prewarmId" in payload:
            payload["prewarmIdHash"] = _hash_diagnostic_hint(str(payload.pop("prewarmId") or ""))
        return payload

    def _redacted_status_payload_locked(self) -> dict[str, Any]:
        payload = dict(self._last_status_payload)
        if "prewarmId" in payload:
            payload["prewarmIdHash"] = _hash_diagnostic_hint(str(payload.pop("prewarmId") or ""))
        sidecar_payload = payload.get("sidecarPayload")
        if isinstance(sidecar_payload, dict) and "prewarmId" in sidecar_payload:
            sidecar_payload = dict(sidecar_payload)
            sidecar_payload["prewarmIdHash"] = _hash_diagnostic_hint(str(sidecar_payload.pop("prewarmId") or ""))
            payload["sidecarPayload"] = sidecar_payload
        stop_payload = payload.get("stop")
        if isinstance(stop_payload, dict) and "prewarmId" in stop_payload:
            stop_payload = dict(stop_payload)
            stop_payload["prewarmIdHash"] = _hash_diagnostic_hint(str(stop_payload.pop("prewarmId") or ""))
            payload["stop"] = stop_payload
        return payload

    def _log_start_error(self, exc: Exception) -> None:
        self._last_error = str(exc)
        now = time.monotonic()
        if now - self._last_error_log_at < 60.0:
            logger.debug(f"Rust mic prewarm skipped: {exc}")
            return
        self._last_error_log_at = now
        logger.warning(f"Rust mic prewarm could not start: {exc}")

    def start_if_enabled(
        self,
        *,
        temporary: bool = False,
        prebuffer_ms: int | None = None,
        idle_guard: Callable[[], bool] | None = None,
    ) -> bool:
        if not Config.MIC_ALWAYS_ON and not temporary:
            self.stop(reason="disabled", idle_guard=idle_guard)
            return False
        with self._lock:
            if self._paused_for_active_capture or self._paused_for_device_refresh or self._route_restart_in_progress:
                return False
        return self.start(temporary=temporary, prebuffer_ms=prebuffer_ms, idle_guard=idle_guard)

    def start(
        self,
        *,
        temporary: bool = False,
        prebuffer_ms: int | None = None,
        expected_generation: int | None = None,
        idle_guard: Callable[[], bool] | None = None,
    ) -> bool:
        # A cold hotkey start explicitly requests a prebuffer while Pipecat
        # loads. It is part of the recording, unlike a post-dictation timer.
        recording_start = temporary and prebuffer_ms is not None
        with self._lock:
            if idle_guard is not None and not idle_guard():
                return False
            if expected_generation is not None and self._start_generation != expected_generation:
                return False
            if not recording_start and not Config.MIC_ALWAYS_ON and self.webcam_mic:
                self._pending_active_capture_resume_attempt_at = 0.0
                return False
            if (
                self._paused_for_active_capture
                or self._paused_for_device_refresh
                or self._route_restart_in_progress
                or self._pending_stop_prewarm_id
            ):
                return False
            if self._prewarm_id:
                self._recording_prebuffer = recording_start
                self._temporary_idle_prewarm = bool(temporary and not Config.MIC_ALWAYS_ON)
                # In-place demotion already returned the live stream. Close
                # the resume timer here so a later device refresh cannot
                # count idle time as a capture gap.
                if self._pending_active_capture_resume_attempt_at:
                    self._pending_active_capture_resume_attempt_at = 0.0
                    self._active_capture_resume_ready_count += 1
                    self._last_active_capture_resume_gap_ms = 0.0
                    self._last_active_capture_stop_to_ready_ms = None
                return True
            if self._start_in_progress:
                return False
            self._start_in_progress = True
            self._recording_prebuffer = recording_start
            self._start_settled.clear()
            start_generation = self._start_generation
            active_resume_started_at = self._pending_active_capture_resume_attempt_at
            active_resume_detach_at = self._last_active_capture_detach_at

        attempt_started = time.monotonic()
        shell_started: float | None = None
        shell_response_ms: float | None = None
        started_prewarm_id = ""
        with self._lock:
            self._last_start_attempt_at = attempt_started
            self._last_start_duration_ms = None
            self._last_start_response_ms = None
            self._last_start_success = False
            self._record_event_locked("start_attempt", "start")

        try:
            payload = (
                self._build_start_payload()
                if prebuffer_ms is None
                else self._build_start_payload(prebuffer_ms=prebuffer_ms)
            )
            # These values validate the Python-side route lease only. Keep
            # them out of the private shell IPC payload so configuration
            # metadata is not copied into a transport that does not need it.
            configured_device = str(payload.pop("_configuredDevice", "default"))
            favorite_mic = str(payload.pop("_favoriteMic", ""))
            # Legacy numeric selections only acquire a label during resolution.
            if _WEBCAM_MIC.search(str(payload.get("portAudioLabel") or "")):
                with self._lock:
                    if self._start_generation == start_generation:
                        self._resolved_webcam_route = (configured_device, favorite_mic)
                    if not recording_start and not Config.MIC_ALWAYS_ON:
                        self._pending_active_capture_resume_attempt_at = 0.0
                        return False
            # A Meeting may have claimed the input while PortAudio resolved
            # the route. Avoid opening a webcam just to close it again.
            with self._lock:
                if self._meeting_capture_reserved:
                    return False
            shell_started = time.monotonic()
            response = self._shell_call(
                "audioPrewarmStart", payload, timeout_seconds=LIVE_MIC_START_TIMEOUT_SECONDS if recording_start else 2.0
            )
            shell_response_ms = round(max(0.0, time.monotonic() - shell_started) * 1000.0, 3)
            response_payload = response.get("payload") if isinstance(response, dict) else None
            if not isinstance(response_payload, dict):
                response_payload = {}
            if not bool(response.get("success")):
                error_code = str(response.get("errorCode") or "audioPrewarmStartFailed")
                fallback_reason = str(response.get("fallbackReason") or error_code)
                raise RuntimeError(f"{error_code}: {fallback_reason}")
            prewarm_id = str(response_payload.get("prewarmId") or "").strip()
            if not prewarm_id:
                raise RuntimeError("audioPrewarmStart did not return prewarmId")
            started_prewarm_id = prewarm_id

            with self._lock:
                keep_started_session = (
                    self._start_generation == start_generation
                    and (Config.MIC_ALWAYS_ON or (temporary and (recording_start or not self.webcam_mic)))
                    and not (self._paused_for_active_capture or self._paused_for_device_refresh)
                )
                if keep_started_session:
                    # Reserve the returned session before releasing the lock.
                    # A concurrent stop can then see and close this exact ID.
                    self._prewarm_id = prewarm_id
            if not keep_started_session:
                self._stop_owned_prewarm(prewarm_id, reason="disabled_after_start")
                with self._lock:
                    self._prewarm_id = ""
                    self._prewarm_payload = {}
                    self._stream_signature = {}
                    self._temporary_idle_prewarm = False
                    self._last_start_duration_ms = round(
                        max(0.0, time.monotonic() - attempt_started) * 1000.0,
                        3,
                    )
                    self._last_start_response_ms = shell_response_ms
                    self._last_start_success = False
                    self._record_transition_locked("start_discarded", "disabled_after_start")
                    self._record_event_locked(
                        "start_discarded",
                        "disabled_after_start",
                        prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                    )
                return False

            with self._lock:
                if self._start_generation != start_generation or self._prewarm_id != prewarm_id:
                    self._last_start_duration_ms = round(
                        max(0.0, time.monotonic() - attempt_started) * 1000.0,
                        3,
                    )
                    self._last_start_response_ms = shell_response_ms
                    self._last_start_success = False
                    self._record_transition_locked("start_discarded", "superseded_after_start")
                    self._record_event_locked(
                        "start_discarded",
                        "superseded_after_start",
                        prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                    )
                    return False
                self._prewarm_payload = dict(response_payload)
                self._temporary_idle_prewarm = bool(temporary and not Config.MIC_ALWAYS_ON)
                self._stream_signature = {
                    "sample_rate": int(payload["sampleRate"]),
                    "target_channels": int(payload["channels"]),
                    "block_size": int(payload["blockSize"]),
                    "device_preference": str(payload.get("devicePreference") or "default"),
                    "port_audio_label": str(payload.get("portAudioLabel") or ""),
                    "native_endpoint_id_hash": str(payload.get("nativeEndpointIdHash") or ""),
                    # DeviceMonitor and Settings rebuild the idle prewarm when
                    # either value changes. Keeping the exact configuration
                    # beside the resolved route lets the hotkey path validate
                    # the lease without another PortAudio/IMMDevice inventory.
                    "configured_device": configured_device or "default",
                    "favorite_mic": favorite_mic,
                    "route_generation": self._route_generation + 1,
                }
                self._route_generation += 1
                self._stream_started_at = time.monotonic()
                self._stream_start_count += 1
                if active_resume_started_at > 0:
                    resume_ready_ms = round(
                        max(0.0, self._stream_started_at - active_resume_started_at) * 1000.0,
                        3,
                    )
                    stop_to_ready_ms = (
                        round(max(0.0, self._stream_started_at - active_resume_detach_at) * 1000.0, 3)
                        if active_resume_detach_at > 0
                        else None
                    )
                    self._last_active_capture_resume_gap_ms = resume_ready_ms
                    self._last_active_capture_stop_to_ready_ms = stop_to_ready_ms
                    if stop_to_ready_ms is not None:
                        self._max_active_capture_stop_to_ready_ms = max(
                            value
                            for value in (
                                self._max_active_capture_stop_to_ready_ms,
                                stop_to_ready_ms,
                            )
                            if value is not None
                        )
                    self._active_capture_resume_ready_count += 1
                    self._pending_active_capture_resume_attempt_at = 0.0
                self._last_error = ""
                self._last_start_duration_ms = round(
                    max(0.0, time.monotonic() - attempt_started) * 1000.0,
                    3,
                )
                self._last_start_response_ms = shell_response_ms
                self._last_start_success = True
                self._record_transition_locked("started", "start")
                self._record_event_locked(
                    "started",
                    "start",
                    prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                    sampleRate=int(payload["sampleRate"]),
                    channels=int(payload["channels"]),
                    blockSize=int(payload["blockSize"]),
                    devicePreference=str(payload.get("devicePreference") or "default"),
                    nativeEndpointIdHash=str(payload.get("nativeEndpointIdHash") or ""),
                    responseMs=shell_response_ms,
                    durationMs=self._last_start_duration_ms,
                    activeCaptureResumeGapMs=(
                        self._last_active_capture_resume_gap_ms if active_resume_started_at > 0 else None
                    ),
                    activeCaptureStopToReadyMs=(
                        self._last_active_capture_stop_to_ready_ms if active_resume_started_at > 0 else None
                    ),
                    temporaryIdlePrewarm=self._temporary_idle_prewarm,
                )
            logger.info("Rust mic prewarm session active")
            return True
        except Exception as exc:
            if started_prewarm_id:
                self._stop_owned_prewarm(
                    started_prewarm_id,
                    reason="start_failed_after_sidecar_start",
                )
            with self._lock:
                self._prewarm_id = ""
                self._prewarm_payload = {}
                self._stream_signature = {}
                self._temporary_idle_prewarm = False
                self._last_start_duration_ms = round(
                    max(0.0, time.monotonic() - attempt_started) * 1000.0,
                    3,
                )
                if shell_started is not None and shell_response_ms is None:
                    shell_response_ms = round(
                        max(0.0, time.monotonic() - shell_started) * 1000.0,
                        3,
                    )
                self._last_start_response_ms = shell_response_ms
                self._last_start_success = False
                if active_resume_started_at > 0:
                    self._active_capture_resume_failed_count += 1
                    self._pending_active_capture_resume_attempt_at = 0.0
                self._record_event_locked(
                    "start_failed",
                    "start",
                    errorType=type(exc).__name__,
                    error=str(exc),
                    responseMs=shell_response_ms,
                    durationMs=self._last_start_duration_ms,
                )
            self._log_start_error(exc)
            return False
        finally:
            with self._lock:
                # A rejected recording start owns no ring. Leaving its flag
                # set would suppress even a later explicit Always On enable.
                if not self._prewarm_id and not self._pending_stop_prewarm_id:
                    self._recording_prebuffer = False
                self._start_in_progress = False
                self._start_settled.set()

    def _build_start_payload(self, *, prebuffer_ms: int | None = None) -> dict[str, Any]:
        sample_rate = int(getattr(Config, "SAMPLE_RATE", 16000) or 16000)
        channels = max(1, int(getattr(Config, "CHANNELS", 1) or 1))
        block_size = max(64, int(getattr(Config, "MIC_BLOCK_SIZE", 512) or 512))
        configured_prebuffer_ms = int(getattr(Config, "MIC_PREBUFFER_MS", 400) or 0)
        requested_prebuffer_ms = configured_prebuffer_ms if prebuffer_ms is None else int(prebuffer_ms)
        # Normal idle prewarm stays on the user's short rolling buffer. An
        # explicit hotkey may request a longer, still tightly bounded buffer
        # while the lazily loaded transcription runtime becomes ready. The
        # Rust sidecar enforces the same upper bound at its IPC boundary.
        effective_prebuffer_ms = max(0, min(6000, requested_prebuffer_ms))
        device_preference = str(getattr(Config, "MIC_DEVICE", "default") or "default")
        selection = self._device_selection_payload(
            device_preference,
            sample_rate=sample_rate,
            channels=channels,
        )
        return {
            "sampleRate": sample_rate,
            "channels": channels,
            "blockSize": block_size,
            "devicePreference": selection.get("devicePreference") or device_preference,
            "portAudioLabel": selection.get("portAudioLabel") or "",
            "nativeEndpointIdHash": selection.get("nativeEndpointIdHash") or None,
            "_configuredDevice": device_preference,
            "_favoriteMic": str(getattr(Config, "FAVORITE_MIC", "") or ""),
            "prebufferMs": effective_prebuffer_ms,
            "frameProtocol": {
                "magic": "SAF1",
                "version": AUDIO_FRAME_VERSION,
                "headerBytes": AUDIO_FRAME_HEADER_LEN,
                "sampleFormat": "pcm_i16_le",
            },
        }

    def _device_selection_payload(
        self,
        device_preference: str,
        *,
        sample_rate: int,
        channels: int,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "devicePreference": str(device_preference or "default"),
            "portAudioLabel": "",
            "nativeEndpointIdHash": None,
        }
        requested_device = str(device_preference or "default").strip() or "default"
        favorite_mic = str(getattr(Config, "FAVORITE_MIC", "") or "").strip()
        default_requested = requested_device in {"default", "None"}
        resolved_non_default = False
        if default_requested and not favorite_mic:
            result["devicePreference"] = "default"
            return result
        sounddevice = _load_sounddevice_once()
        if sounddevice is None:
            return result
        inventory = InputDeviceInventory(sounddevice, sample_rate=sample_rate, channels=channels)
        try:
            resolved = resolve_input_microphone_device(
                sounddevice,
                inventory=inventory,
                device_name=requested_device,
                favorite_name=favorite_mic,
                logger=logger,
            )
            if resolved not in ("", None):
                result["devicePreference"] = str(resolved)
                resolved_non_default = result["devicePreference"] not in {"default", "None"}
        except Exception:
            pass
        try:
            native_endpoints = capture_endpoint_inventory(self._shell_call, collect_native_capture_endpoint_inventory)
            mappings = build_input_endpoint_mappings(
                sounddevice, inventory=inventory, native_endpoints=native_endpoints
            )
            match = match_input_endpoint(mappings, str(result["devicePreference"] or "default").strip())
            if match is not None:
                result["portAudioLabel"] = match.portaudio_name
                result["nativeEndpointIdHash"] = match.native_endpoint_id_hash
            elif resolved_non_default:
                endpoint = match_native_endpoint_by_label(native_endpoints, favorite_mic or device_preference)
                if endpoint is not None:
                    result["portAudioLabel"] = favorite_mic or device_preference
                    result["nativeEndpointIdHash"] = endpoint.endpoint_id_hash
        except Exception:
            if default_requested and not resolved_non_default:
                result["devicePreference"] = "default"
        return result

    @staticmethod
    def _normalized_device_preference(value: object) -> str:
        normalized = "default" if value is None else str(value).strip()
        return "default" if normalized in {"", "None", "default"} else normalized

    @classmethod
    def _device_identity_matches(
        cls,
        signature: dict[str, Any],
        requested_selection: dict[str, Any],
    ) -> bool:
        """Compare capture identities without trusting mutable PortAudio indexes.

        A native endpoint hash identifies a selected physical endpoint across
        PortAudio refreshes.  If either side expects such an endpoint, both
        hashes must be present and equal.  The only hashless identity that can
        be adopted is the explicit Windows default endpoint; a non-default
        capture without a native hash must take the normal fresh-capture path.
        """

        stored_hash = str(signature.get("native_endpoint_id_hash") or "").strip()
        requested_hash = str(requested_selection.get("nativeEndpointIdHash") or "").strip()
        if stored_hash or requested_hash:
            return bool(stored_hash and requested_hash and stored_hash == requested_hash)

        stored_preference = cls._normalized_device_preference(signature.get("device_preference"))
        requested_preference = cls._normalized_device_preference(requested_selection.get("devicePreference"))
        return stored_preference == requested_preference == "default"

    def attach_active_capture(
        self,
        _callback: Callable[[Any, int, Any, Any], None] | None = None,
        *,
        sample_rate: int,
        target_channels: int,
        block_size: int,
        device: object,
    ) -> dict[str, Any] | None:
        # Device identity was resolved when this exact prewarm session started.
        # DeviceMonitor and Settings tear down/rebuild that session whenever the
        # route can change, while Rust still compares the endpoint actually
        # opened by prewarm with the endpoint opened by capture. Re-running
        # PortAudio compatibility probes plus audioEndpointInventory here made
        # every warm hotkey pay a highly variable cold-device cost.
        with self._lock:
            if not Config.MIC_ALWAYS_ON and not self._temporary_idle_prewarm:
                return None
            if (
                self._paused_for_active_capture
                or self._paused_for_device_refresh
                or self._route_restart_in_progress
                or self._held_route_stale
                or self._pending_stop_prewarm_id
                or self._active_capture_attached
                or not self._prewarm_id
            ):
                return None
            signature = dict(self._stream_signature)
            if int(signature.get("sample_rate") or 0) != int(sample_rate):
                return None
            if int(signature.get("target_channels") or 0) != int(target_channels):
                return None
            if int(signature.get("block_size") or 0) != int(block_size):
                return None
            candidate_prewarm_id = self._prewarm_id
            requested_device = self._normalized_device_preference(device)
            stored_device = self._normalized_device_preference(signature.get("device_preference"))
            configured_device = str(getattr(Config, "MIC_DEVICE", "default") or "default")
            favorite_mic = str(getattr(Config, "FAVORITE_MIC", "") or "")
            device_identity_matches = bool(
                requested_device == stored_device
                and configured_device == str(signature.get("configured_device") or "default")
                and favorite_mic == str(signature.get("favorite_mic") or "")
            )
            if not device_identity_matches:
                stored_endpoint_hash = str(signature.get("native_endpoint_id_hash") or "").strip()
                rejection_reason = "device_route_generation_mismatch"
                self._adoption_device_identity_rejection_count += 1
                self._last_adoption_rejection_reason = rejection_reason
                self._record_transition_locked(
                    "adoption_rejected",
                    rejection_reason,
                )
                self._record_event_locked(
                    "adoption_rejected",
                    rejection_reason,
                    prewarmIdHash=_hash_diagnostic_hint(candidate_prewarm_id),
                    storedNativeEndpointIdHash=stored_endpoint_hash or None,
                    routeGeneration=signature.get("route_generation"),
                )
                return None

            prewarm_id = self._prewarm_id
            self._temporary_idle_prewarm = False
            # From here on the attached capture protects the stream. Afterwards it
            # is an ordinary idle stream that a device refresh has to replace.
            self._recording_prebuffer = False
            self._active_capture_attached = True
            self._paused_for_active_capture = True
            self._pending_adoption_prewarm_id = prewarm_id
            self._active_capture_pause_count += 1
            self._adoption_count += 1
            self._last_adopted_prewarm_id_hash = _hash_diagnostic_hint(prewarm_id)
            self._record_transition_locked("adopted_for_capture", "active_capture")
            self._record_event_locked(
                "adopted_for_capture",
                "active_capture",
                prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                sampleRate=sample_rate,
                targetChannels=target_channels,
                blockSize=block_size,
            )
            return {
                "engine": self.engine,
                "prewarmId": prewarm_id,
                "prewarm_id": prewarm_id,
                "signature": signature,
                "captureRoute": {
                    "devicePreference": str(signature.get("device_preference") or "default"),
                    "portAudioLabel": str(signature.get("port_audio_label") or ""),
                    "nativeEndpointIdHash": (str(signature.get("native_endpoint_id_hash") or "") or None),
                },
                "routeGeneration": signature.get("route_generation"),
                "start": self._redacted_start_payload_locked(),
                "device": str(device),
            }

    def leased_capture_device_preference(
        self,
        *,
        sample_rate: int,
        target_channels: int,
        block_size: int,
        wait_for_start: bool = False,
    ) -> str | None:
        """Return the already-resolved PortAudio preference for this warm route.

        This is a read-only hint for constructing ``MicrophoneInput``. It does
        not attach, consume, or otherwise mutate the prewarm lease; the later
        ``attach_active_capture`` call remains the ownership boundary and Rust
        still validates the actual native endpoint before exposing audio.
        """

        # A cold start can arrive while the backend is still opening its
        # first idle client. Only the off-loop caller may join that start.
        if wait_for_start and not self._start_settled.wait(timeout=3.0):
            raise RuntimeError("Rust audio capture start failed: initial microphone prewarm did not settle")

        with self._lock:
            if not Config.MIC_ALWAYS_ON and not self._temporary_idle_prewarm:
                return None
            if (
                self._paused_for_active_capture
                or self._paused_for_device_refresh
                or self._route_restart_in_progress
                or self._held_route_stale
                or self._pending_stop_prewarm_id
                or self._active_capture_attached
                or not self._prewarm_id
            ):
                return None
            signature = self._stream_signature
            if int(signature.get("sample_rate") or 0) != int(sample_rate):
                return None
            if int(signature.get("target_channels") or 0) != int(target_channels):
                return None
            if int(signature.get("block_size") or 0) != int(block_size):
                return None
            configured_device = str(getattr(Config, "MIC_DEVICE", "default") or "default")
            favorite_mic = str(getattr(Config, "FAVORITE_MIC", "") or "")
            if configured_device != str(signature.get("configured_device") or "default"):
                return None
            if favorite_mic != str(signature.get("favorite_mic") or ""):
                return None
            return self._normalized_device_preference(signature.get("device_preference"))

    def _consume_adopted_lease_locked(self, prewarm_id: str) -> None:
        # A capture can consume the idle ID before the first live frame.
        # Its confirmed Stop may still return a new ID on the same route.
        if self._prewarm_id == prewarm_id:
            self._last_committed_prewarm_payload = dict(self._prewarm_payload)
            self._last_committed_stream_signature = dict(self._stream_signature)
            self._prewarm_id = ""
            self._prewarm_payload = {}
            self._stream_signature = {}

    def commit_active_capture(self, prewarm_id: str) -> bool:
        """Commit a leased prewarm only after native capture returned ready.

        Keeping the local prewarm id until this point prevents a failed or lost
        capture-start response from silently erasing ownership and sending the
        watchdog into an endless restart loop.
        """
        with self._lock:
            if not prewarm_id or self._pending_adoption_prewarm_id != prewarm_id:
                return False
            self._consume_adopted_lease_locked(prewarm_id)
            self._pending_adoption_prewarm_id = ""
            self._adoption_commit_count += 1
            self._record_transition_locked("adoption_committed", "active_capture")
            self._record_event_locked(
                "adoption_committed",
                "active_capture",
                prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
            )
            return True

    def adopt_demoted_prewarm(
        self,
        prewarm_id: str,
        *,
        payload: dict[str, Any] | None = None,
    ) -> bool:
        """Adopt an idle prewarm demoted in place from the active WASAPI capture.

        Preserves the exact route lease and endpoint identity without repeating
        PortAudio enumeration, ``audioEndpointInventory``, or spawning a second
        sidecar process. Fails closed if device settings changed mid-capture.
        """
        normalized_id = str(prewarm_id or "").strip()
        if not normalized_id:
            return False
        should_stop_orphan = False
        with self._lock:
            signature = dict(self._last_committed_stream_signature)
            configured_device = str(getattr(Config, "MIC_DEVICE", "default") or "default")
            favorite_mic = str(getattr(Config, "FAVORITE_MIC", "") or "")
            config_matches = (
                bool(signature)
                and configured_device == str(signature.get("configured_device") or "default")
                and favorite_mic == str(signature.get("favorite_mic") or "")
                and int(signature.get("route_generation") or 0) == int(self._route_generation)
            )
            can_adopt = (
                bool(Config.MIC_ALWAYS_ON)
                and config_matches
                and not self._meeting_capture_reserved
                and not self._paused_for_device_refresh
                and not self._route_restart_in_progress
                and not self._pending_stop_prewarm_id
                and not self._prewarm_id
            )
            if not can_adopt:
                should_stop_orphan = True
            else:
                self._active_capture_attached = False
                self._paused_for_active_capture = False
                self._pending_adoption_prewarm_id = ""
                self._temporary_idle_prewarm = False
                self._prewarm_id = normalized_id
                self._stream_signature = signature
                merged_payload = dict(self._last_committed_prewarm_payload)
                if isinstance(payload, dict):
                    merged_payload.update(
                        {
                            k: v
                            for k, v in payload.items()
                            if k
                            in (
                                "prewarmId",
                                "nativeEndpointIdHash",
                                "endpointSelection",
                                "sidecarPid",
                                "sidecarPathHash",
                                "handoffMode",
                            )
                        }
                    )
                merged_payload["prewarmId"] = normalized_id
                self._prewarm_payload = merged_payload
                self._last_start_success = True
                self._last_error = ""
                self._record_transition_locked("demoted_from_capture", "in_place_demotion")
                self._record_event_locked(
                    "demoted_from_capture",
                    "in_place_demotion",
                    prewarmIdHash=_hash_diagnostic_hint(normalized_id),
                )
                return True
        if should_stop_orphan:
            self._stop_owned_prewarm(normalized_id, reason="demoted_prewarm_rejected")
        return False

    def rollback_active_capture(self, prewarm_id: str, *, consumed: bool = False) -> bool:
        """Validate a rejected open, or retire a consumed lease after confirmed Stop."""
        with self._lock:
            if not prewarm_id or self._pending_adoption_prewarm_id != prewarm_id:
                return False
            if consumed:
                self._consume_adopted_lease_locked(prewarm_id)
            self._pending_adoption_prewarm_id = ""
            self._active_capture_attached = False
            self._paused_for_active_capture = consumed
            self._adoption_rollback_count += 1
            self._record_transition_locked("adoption_rolled_back", "capture_start_failed")
            self._record_event_locked(
                "adoption_rolled_back",
                "capture_start_failed",
                prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
            )
        if consumed:
            # The stop owner adopts the returned idle ID or resumes policy
            # after cleanup. Never replace that stream from the watchdog.
            return False
        # The shell may have consumed the prewarm before its capture response was
        # lost. Querying through the normal health boundary either keeps a still
        # active session or clears/restarts a consumed one.
        return self.ensure_healthy(reason="capture_start_failed")

    def detach_active_capture(
        self,
        _callback: Callable[[Any, int, Any, Any], None] | None = None,
    ) -> bool:
        with self._lock:
            if self._pending_adoption_prewarm_id:
                # Only this provisional capture can confirm its Stop.
                return False
            self._active_capture_attached = False
            self._last_active_capture_detach_at = time.monotonic()
            self._record_event_locked("detached_active_capture", "active_capture")
            return bool(self._prewarm_id)

    def pause_for_meeting_capture(self) -> bool:
        """Reserve the input before a separate Meeting worker opens its mic.

        Stopping or starting a webcam's microphone reconfigures its USB device
        and can break the camera that Teams is already using. Keep a running
        webcam client open instead: Meeting capture then shares its stream and
        the device never changes state. Any other idle client is retired first.
        """
        with self._lock:
            if self._active_capture_attached:
                return False
            self._meeting_capture_reserved = True
            self._paused_for_active_capture = True
            if (
                Config.MIC_ALWAYS_ON
                and self._prewarm_id
                and not self._pending_stop_prewarm_id
                and (self._holds_meeting_prewarm_locked() or self.webcam_mic)
            ):
                self._meeting_held_prewarm_id = self._prewarm_id
                self._record_event_locked("held_for_meeting", "meeting_capture")
                return True
        self.pause_for_active_capture()
        # A concurrent start may only learn its native ID after the pause.
        # Its finally block signals after cleaning up that late producer.
        return self._start_settled.wait(timeout=3.0) and self.capture_pause_settled

    def release_meeting_capture(self) -> bool:
        with self._lock:
            if not self._meeting_capture_reserved:
                return False
            self._meeting_capture_reserved = False
            self._paused_for_active_capture = False
            if self._holds_meeting_prewarm_locked() and (
                str(getattr(Config, "MIC_DEVICE", "default") or "default"),
                str(getattr(Config, "FAVORITE_MIC", "") or ""),
            ) != (
                str(self._stream_signature.get("configured_device") or "default"),
                str(self._stream_signature.get("favorite_mic") or ""),
            ):
                self._held_route_stale = True
            self._meeting_held_prewarm_id = ""
            return True

    def _revalidate_held_route(self) -> None:
        """Keep a client held through a Meeting only if its route still applies."""
        with self._lock:
            if not self._held_route_stale:
                return
            prewarm_id = self._prewarm_id
            signature = dict(self._stream_signature)
        payload: dict[str, Any] = {}
        if prewarm_id:
            try:
                payload = self._build_start_payload()
            except Exception as exc:
                logger.debug("Held microphone route could not be resolved: {}", type(exc).__name__)
        with self._lock:
            self._held_route_stale = False
            if not prewarm_id or self._prewarm_id != prewarm_id or self._active_capture_attached:
                return
            # A PortAudio index can move while the same endpoint stays open. An
            # unnamed Windows default may now be another device, so reopen it.
            if payload.get("nativeEndpointIdHash") and self._device_identity_matches(signature, payload):
                self._route_generation += 1
                self._stream_signature.update(
                    device_preference=str(payload.get("devicePreference") or "default"),
                    port_audio_label=str(payload.get("portAudioLabel") or ""),
                    configured_device=str(payload.get("_configuredDevice") or "default"),
                    favorite_mic=str(payload.get("_favoriteMic") or ""),
                    route_generation=self._route_generation,
                )
                return
        self.stop(reason="meeting_route_changed")

    def pause_for_active_capture(self) -> bool:
        with self._lock:
            # A Settings change during a Meeting must not close the webcam.
            if self._holds_meeting_prewarm_locked():
                return True
            # Settings can request another pause after native capture adopted
            # the idle producer but before its first live frame commits it.
            # Only that capture may finish or roll back the handoff.
            if self._active_capture_attached:
                return False
            had_active_stream = bool(self._prewarm_id or self._pending_stop_prewarm_id or self._start_in_progress)
            self._paused_for_active_capture = True
            self._active_capture_attached = False
            self._pending_adoption_prewarm_id = ""
            self._active_capture_pause_count += 1
            self._record_event_locked("pause_active_capture", "active_capture")
        self.stop(reason="active_capture")
        return had_active_stream

    def finish_capture_without_prewarm(self) -> None:
        """Allow future route changes without starting another audio client."""
        with self._lock:
            if not self._active_capture_attached and not self._meeting_capture_reserved:
                self._paused_for_active_capture = False

    def resume_after_active_capture(
        self,
        *,
        temporary: bool = False,
        prebuffer_ms: int | None = None,
        idle_guard: Callable[[], bool] | None = None,
    ) -> bool:
        with self._lock:
            if idle_guard is not None and not idle_guard():
                return False
            # A queued idle resume or a route update cannot override a
            # Meeting's pause, including its device test and paused state.
            if self._meeting_capture_reserved or self._pending_adoption_prewarm_id:
                return False
            self._paused_for_active_capture = False
            self._active_capture_attached = False
            self._active_capture_resume_count += 1
            self._last_active_capture_resume_attempt_at = time.monotonic()
            self._pending_active_capture_resume_attempt_at = self._last_active_capture_resume_attempt_at
            self._record_event_locked("resume_active_capture", "active_capture")
        self._revalidate_held_route()
        started = self.start_if_enabled(
            temporary=temporary,
            prebuffer_ms=prebuffer_ms,
            idle_guard=idle_guard,
        )
        if not started:
            with self._lock:
                if self._pending_active_capture_resume_attempt_at:
                    self._active_capture_resume_failed_count += 1
                    self._pending_active_capture_resume_attempt_at = 0.0
                    self._record_event_locked(
                        "active_capture_resume_failed",
                        "active_capture",
                    )
        return started

    def quiesce_for_device_refresh(self) -> None:
        with self._lock:
            self._resolved_webcam_route = None
            # Native capture may already have consumed this ID while Python
            # still awaits its first live frame. Keep that provisional handoff
            # intact; the capture owner performs the eventual idle resume.
            if self._active_capture_attached:
                return
            # The same applies to the buffer of a dictation that is still loading:
            # it already contains the user's first words.
            if self._recording_prebuffer and (self._prewarm_id or self._start_in_progress):
                return
            # The held client lives in the native worker, so PortAudio can
            # refresh without closing it. Check its route after the Meeting.
            if self._holds_meeting_prewarm_locked():
                self._held_route_stale = True
                return
            self._device_refresh_generation += 1
            # A deferred PortAudio refresh can quiesce again before its
            # successful retry resumes us. The first stop clears the native
            # lease, but must not erase that outstanding resume obligation.
            if (
                self._prewarm_id or self._pending_stop_prewarm_id or self._start_in_progress
            ) and not self._paused_for_device_refresh:
                self._paused_for_device_refresh = True
                self._device_refresh_pause_count += 1
                self._record_transition_locked("device_refresh_pause", "device_refresh")
                self._record_event_locked("device_refresh_pause", "device_refresh")
        self.stop(reason="device_refresh")

    def resume_after_device_refresh(self) -> bool:
        with self._lock:
            should_resume = self._paused_for_device_refresh
            generation = self._start_generation
            refresh_generation = self._device_refresh_generation
        if not should_resume:
            return False
        # A refresh may invalidate a start before its native ID is known.
        # Join that start's cleanup before replacing it, without waiting
        # indefinitely on the device-monitor thread. On timeout the watchdog
        # can recover once cleanup settles; do not retain a permanent pause.
        settled = self._start_settled.wait(timeout=3.0)
        with self._lock:
            if self._device_refresh_generation != refresh_generation or not self._paused_for_device_refresh:
                return False
            self._paused_for_device_refresh = False
            self._device_refresh_resume_count += 1
            self._record_transition_locked("device_refresh_resume", "device_refresh")
            self._record_event_locked("device_refresh_resume", "device_refresh")
        if not settled or not Config.MIC_ALWAYS_ON:
            return False
        return self.start(expected_generation=generation)

    def restart_for_route_change(self, *, idle_guard: Callable[[], bool] | None = None) -> bool:
        """Settle an old idle start before publishing the changed Settings route.

        DeviceMonitor resumes on its own thread while the controller restores
        the favorite's new index. Invalidate that old start even before it has
        returned an ID, then join its cleanup outside the state lock. This work
        happens during device reconciliation, never on the normal hotkey path.
        """
        with self._lock:
            request_generation = self._route_restart_cancel_generation
        with self._route_restart_lock:
            with self._lock:
                if idle_guard is not None and not idle_guard():
                    return False
                if self._route_restart_cancel_generation != request_generation:
                    return False
                # The controller checked idle before entering its worker. A
                # hotkey or device refresh may have acquired the lease since
                # then; its eventual resume will use the current Settings route.
                if self._paused_for_active_capture or self._active_capture_attached or self._paused_for_device_refresh:
                    return False
                self._route_restart_in_progress = True
                generation = self._start_generation + 1
            try:
                self.stop(reason="settings_route_changed", **({"idle_guard": idle_guard} if idle_guard else {}))
                if not self._start_settled.wait(timeout=3.0):
                    return False
                with self._lock:
                    if self._start_generation != generation or self._pending_stop_prewarm_id:
                        return False
            finally:
                with self._lock:
                    self._route_restart_in_progress = False
            if not Config.MIC_ALWAYS_ON:
                return False
            return self.start(expected_generation=generation, idle_guard=idle_guard)

    def ensure_healthy(
        self,
        *,
        reason: str = "watchdog",
        max_callback_gap_seconds: float | None = None,
    ) -> bool:
        callback_gap_seconds = max_callback_gap_seconds
        if callback_gap_seconds is None or not math.isfinite(callback_gap_seconds) or callback_gap_seconds <= 0:
            callback_gap_seconds = 15.0
        with self._lock:
            if self._route_restart_in_progress:
                return False
            pending_stop = self._pending_stop_prewarm_id
            temporary_idle_prewarm = bool(self._temporary_idle_prewarm)
        if pending_stop and not self._stop_owned_prewarm(pending_stop, reason="pending_stop_retry"):
            return False
        if not Config.MIC_ALWAYS_ON and self.webcam_mic and not self.is_active:
            return False
        if not Config.MIC_ALWAYS_ON and not temporary_idle_prewarm:
            self.stop(reason=f"{reason}:disabled")
            return False
        with self._lock:
            if self._paused_for_active_capture or self._paused_for_device_refresh:
                return False
            prewarm_id = self._prewarm_id
            status_generation = self._start_generation
            active = bool(prewarm_id)
            had_previous_session = (
                self._stream_start_count > 0 or self._stream_close_count > 0 or bool(self._last_transition)
            )
            self._last_health_check_at = time.monotonic()
            self._last_health_check_reason = reason
            self._last_health_check_active = active
            self._last_health_response_ms = None
            self._last_health_error = ""
        if active:
            status_started = time.monotonic()
            try:
                response = self._shell_call(
                    "audioPrewarmStatus",
                    {"prewarmId": prewarm_id},
                    timeout_seconds=1.0,
                )
            except Exception as exc:
                response = {
                    "success": False,
                    "errorCode": "audioPrewarmStatusException",
                    "fallbackReason": str(exc),
                    "payload": {
                        "active": False,
                        "prewarmId": prewarm_id,
                        "reason": "statusException",
                    },
                }
            response_ms = round(max(0.0, time.monotonic() - status_started) * 1000.0, 3)
            response_payload = response.get("payload") if isinstance(response, dict) else None
            if not isinstance(response_payload, dict):
                response_payload = {}
            success = bool(response.get("success")) if isinstance(response, dict) else False
            error_code = str(response.get("errorCode") or "") if isinstance(response, dict) else ""
            if not success and error_code == "unknownCommand":
                with self._lock:
                    self._last_status_payload = dict(response_payload)
                    self._last_health_response_ms = response_ms
                    self._last_health_error = "unknownCommand"
                    self._record_event_locked(
                        "health_status_unknown",
                        reason,
                        errorCode="unknownCommand",
                        responseMs=response_ms,
                    )
                return True
            if not success and error_code in _TRANSIENT_HEALTH_STATUS_ERRORS:
                health_error = str(
                    response.get("fallbackReason") or response_payload.get("reason") or error_code or "statusUnknown"
                )
                with self._lock:
                    self._last_status_payload = dict(response_payload)
                    self._last_health_check_active = True
                    self._last_health_response_ms = response_ms
                    self._last_health_error = health_error
                    self._record_event_locked(
                        "health_status_unknown",
                        reason,
                        errorCode=error_code,
                        healthError=health_error,
                        responseMs=response_ms,
                    )
                logger.debug(
                    f"Rust mic prewarm status unavailable; keeping existing session ({reason}, status={error_code})"
                )
                return True
            status_active = success and bool(response_payload.get("active"))
            observed_frames = response_payload.get("totalAudioFramesObserved")
            audio_age_ms = (
                response_payload.get("sidecarUptimeMs")
                if observed_frames == 0
                else response_payload.get("lastAudioFrameAgoMs")
            )
            audio_stalled = bool(
                status_active
                and isinstance(observed_frames, int)
                and not isinstance(observed_frames, bool)
                and observed_frames >= 0
                and isinstance(audio_age_ms, (int, float))
                and not isinstance(audio_age_ms, bool)
                and math.isfinite(audio_age_ms)
                and audio_age_ms > callback_gap_seconds * 1000.0
            )
            if audio_stalled:
                status_active = False
            needs_stop = audio_stalled or error_code == "audioPrewarmStopPending"
            with self._lock:
                # Status IPC runs outside the state lock. A hotkey, refresh or
                # route change may already own this producer or a replacement.
                if (
                    self._start_generation != status_generation
                    or self._prewarm_id != prewarm_id
                    or self._paused_for_active_capture
                    or self._paused_for_device_refresh
                    or self._active_capture_attached
                ):
                    return False
                self._last_status_payload = dict(response_payload)
                self._last_health_check_active = status_active
                self._last_health_response_ms = response_ms
                self._last_health_error = (
                    "prewarmAudioStalled"
                    if audio_stalled
                    else ("" if status_active else (str(response_payload.get("reason") or error_code or "inactive")))
                )
                if status_active:
                    return True
                self._prewarm_id = ""
                self._prewarm_payload = {}
                self._stream_signature = {}
                if needs_stop:
                    # A stalled or retiring worker may still own its native
                    # client. Reserve its stop before exposing the empty lease.
                    self._pending_stop_prewarm_id = prewarm_id
                self._health_restart_count += 1
                self._record_transition_locked("watchdog_restart", reason)
                self._record_event_locked(
                    "health_restart",
                    reason,
                    prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                    statusActive=status_active,
                    healthError=self._last_health_error or "inactive",
                    responseMs=response_ms,
                )
            logger.warning(
                "Rust mic prewarm session unhealthy; restarting "
                f"({reason}, status={self._last_health_error or 'inactive'})"
            )
            if needs_stop and not self._stop_owned_prewarm(
                prewarm_id,
                reason="prewarm_audio_stalled" if audio_stalled else "pending_stop_retry",
            ):
                return False
            if not Config.MIC_ALWAYS_ON and not temporary_idle_prewarm:
                return False
            return self.start(
                temporary=temporary_idle_prewarm,
                expected_generation=status_generation,
            )
        with self._lock:
            self._last_health_check_active = False
            if had_previous_session:
                self._last_health_error = "missingPrewarmSession"
                self._health_restart_count += 1
                self._record_transition_locked("watchdog_restart", reason)
                self._record_event_locked(
                    "health_restart",
                    reason,
                    healthError="missingPrewarmSession",
                )
        if had_previous_session:
            logger.warning(f"Rust mic prewarm session missing; restarting ({reason})")
        return self.start_if_enabled(temporary=temporary_idle_prewarm)

    def _stop_owned_prewarm(self, prewarm_id: str, *, reason: str) -> bool:
        # A late start response still owns a native producer. An unknown stop
        # must remain visible and block replacement until a later confirmed stop.
        with self._lock:
            if self._pending_stop_prewarm_id and self._pending_stop_prewarm_id != prewarm_id:
                return False
            if self._prewarm_id and self._prewarm_id != prewarm_id:
                return False
            if prewarm_id:
                self._pending_stop_prewarm_id = prewarm_id
        confirmed = self._stop_sidecar_prewarm(prewarm_id, reason=reason)
        with self._lock:
            if confirmed and self._pending_stop_prewarm_id == prewarm_id:
                self._pending_stop_prewarm_id = ""
        return confirmed

    def _stop_sidecar_prewarm(self, prewarm_id: str, *, reason: str) -> bool:
        with self._lock:
            self._last_stop_at = time.monotonic()
            self._last_stop_reason = reason
            self._last_stop_response_ms = None
            self._last_stop_success = False
            self._last_stop_error = ""
        if not prewarm_id:
            with self._lock:
                self._record_event_locked("stop_without_session", reason)
            return True
        stop_started = time.monotonic()
        try:
            response = self._shell_call(
                "audioPrewarmStop",
                {"prewarmId": prewarm_id},
                timeout_seconds=1.0,
            )
            stop_response_ms = round(max(0.0, time.monotonic() - stop_started) * 1000.0, 3)
            response_payload = response.get("payload") if isinstance(response, dict) else None
            if not isinstance(response_payload, dict):
                response_payload = {}
            # A successful command can report noActivePrewarm after an earlier
            # timed-out stop removed the session. Only the native completion
            # acknowledgement releases this producer; absence is not proof.
            response_success = bool(
                isinstance(response, dict) and response.get("success") and response_payload.get("stopped") is True
            )
            response_error = (
                str(
                    response.get("fallbackReason")
                    or response.get("errorCode")
                    or response_payload.get("reason")
                    or "audioPrewarmStopUnconfirmed"
                )
                if isinstance(response, dict) and not response_success
                else ""
            )
            with self._lock:
                self._last_stop_payload = dict(response_payload)
                self._last_stop_response_ms = stop_response_ms
                self._last_stop_success = response_success
                self._last_stop_error = response_error
                self._stream_close_count += 1
                self._record_transition_locked(
                    "closed" if response_success else "close_error",
                    reason,
                )
                self._record_event_locked(
                    "stopped" if response_success else "stop_failed",
                    reason,
                    prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                    success=self._last_stop_success,
                    error=response_error or None,
                    responseMs=stop_response_ms,
                )
            if response_success:
                logger.debug(f"Rust mic prewarm session stopped ({reason})")
            else:
                logger.debug(f"Rust mic prewarm stop was not accepted ({reason}): {response_error}")
            return response_success
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
                self._last_stop_error = str(exc)
                self._last_stop_response_ms = round(
                    max(0.0, time.monotonic() - stop_started) * 1000.0,
                    3,
                )
                self._last_stop_success = False
                self._stream_close_count += 1
                self._record_transition_locked("close_error", reason)
                self._record_event_locked(
                    "stop_failed",
                    reason,
                    prewarmIdHash=_hash_diagnostic_hint(prewarm_id),
                    errorType=type(exc).__name__,
                    error=str(exc),
                    responseMs=self._last_stop_response_ms,
                )
            logger.debug(f"Rust mic prewarm stop failed ({reason}): {exc}")
            return False

    def stop(self, *, reason: str = "stop", idle_guard: Callable[[], bool] | None = None) -> None:
        with self._lock:
            if idle_guard is not None and not idle_guard():
                return
            # Disabling idle prewarm must not stop an already attached capture.
            # Its pending adoption still needs to commit (or roll back) even
            # when Always-on is toggled off during native startup.
            if self._active_capture_attached and (
                reason in {"disabled", "settings_disabled"} or reason.endswith(":disabled")
            ):
                return
            self._start_generation += 1
            if reason != "settings_route_changed":
                self._route_restart_cancel_generation += 1
            prewarm_id = self._prewarm_id or self._pending_stop_prewarm_id
            # Reserve cleanup before exposing the empty public lease. A start
            # on another thread must see the producer whose stop is still owed.
            self._pending_stop_prewarm_id = prewarm_id
            self._prewarm_id = ""
            self._meeting_held_prewarm_id = ""
            self._held_route_stale = False
            self._prewarm_payload = {}
            self._stream_signature = {}
            self._temporary_idle_prewarm = False
            self._recording_prebuffer = False
            self._pending_adoption_prewarm_id = ""
            if reason in {"disabled", "settings_disabled", "shutdown"}:
                self._paused_for_active_capture = self._meeting_capture_reserved
                self._paused_for_device_refresh = False
                self._active_capture_attached = False
            self._last_stop_at = time.monotonic()
            self._last_stop_reason = reason
            self._last_stop_response_ms = None
            self._last_stop_success = False
            self._last_stop_error = ""
        self._stop_owned_prewarm(prewarm_id, reason=reason)
