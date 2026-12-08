"""Recording overlay boundary for installed Tauri builds.

The overlay is rendered by a small Tauri WebView window and controlled through
private shell IPC. Python keeps the old call shape so recording state remains in
the backend, but the standard backend no longer imports or bundles PySide/Tk.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

from loguru import logger

from src.runtime.shell_ipc import available as shell_ipc_available
from src.runtime.shell_ipc import call_shell_ipc

_DISABLE_TAURI_OVERLAY_ENV = "SCRIBER_DISABLE_TAURI_OVERLAY"
_OVERLAY_AUDIO_INTERVAL_SECONDS = 1.0 / 12.0
_OVERLAY_AUDIO_DELTA_EPSILON = 0.015
# Rust bounds UI-thread overlay mutations at two seconds. Leave enough client-side
# headroom for scheduling, response serialization, and the request-bound ACK so a
# successful transition is not cancelled while Tauri is still completing it.
_OVERLAY_TRANSITION_TIMEOUT_SECONDS = 2.75
_OVERLAY_STATUS_TIMEOUT_SECONDS = 0.75
_OVERLAY_AUDIO_TIMEOUT_SECONDS = 0.35


def _overlay_command_timeout_seconds(command: str) -> float:
    if command in {"overlayPrepare", "overlayShow", "overlayHide"}:
        return _OVERLAY_TRANSITION_TIMEOUT_SECONDS
    if command == "overlayAudioLevel":
        return _OVERLAY_AUDIO_TIMEOUT_SECONDS
    return _OVERLAY_STATUS_TIMEOUT_SECONDS


def _tauri_overlay_enabled() -> bool:
    raw = os.getenv(_DISABLE_TAURI_OVERLAY_ENV, "").strip().lower()
    return raw not in {"1", "true", "yes", "on"} and shell_ipc_available()


def _call_overlay_response(
    command: str,
    payload: dict | None = None,
    *,
    log_failure: bool = True,
) -> dict[str, Any]:
    response = call_shell_ipc(
        command,
        payload or {},
        timeout_seconds=_overlay_command_timeout_seconds(command),
    )
    if log_failure and response.get("success") is not True:
        logger.debug(
            "Tauri overlay command {} failed: {} {}",
            command,
            response.get("errorCode"),
            response.get("fallbackReason"),
        )
    return response


def _overlay_state_matches(
    response: dict[str, Any],
    *,
    mode: str,
    visible: bool,
    owner_id: str | None = None,
) -> bool:
    if response.get("success") is not True:
        return False
    payload = response.get("payload")
    if not isinstance(payload, dict):
        return False
    if str(payload.get("mode") or "") != mode or payload.get("visible") is not visible:
        return False
    if owner_id is not None:
        # Rust canonicalizes UUIDs; controller session IDs use compact hex.
        # A same-mode shell preview is not proof this backend show was applied.
        try:
            if payload.get("ownerId") != str(UUID(owner_id)):
                return False
        except ValueError, TypeError, AttributeError:
            return False

    # Logical renderer state is not proof that the native always-on-top window
    # completed its transition. A transparent HWND can remain hit-testable after
    # React has already removed every visible overlay element.
    native_visible = payload.get("nativeVisible")
    if visible:
        return native_visible is True and payload.get("cursorEventsIgnored") is False
    return native_visible is False


_VALID_VISUALIZER_STYLES = frozenset({"bars", "energy_wave", "blue_flame"})
_last_synced_visualizer_settings: tuple[str, int] | None = None


def _configured_overlay_visualizer_settings() -> tuple[str, int]:
    from src.config import Config

    raw_style = str(getattr(Config, "OVERLAY_VISUALIZER_STYLE", "bars") or "bars").strip().lower()
    style = raw_style if raw_style in _VALID_VISUALIZER_STYLES else "bars"
    try:
        bar_count = max(16, min(128, int(getattr(Config, "VISUALIZER_BAR_COUNT", 60))))
    except (TypeError, ValueError):
        bar_count = 60
    return style, bar_count


def _show_overlay_mode(
    mode: str,
    *,
    owner_id: str | None = None,
    error_category: str | None = None,
    visualizer_style: str | None = None,
    visualizer_bar_count: int | None = None,
) -> dict[str, Any]:
    """Make a show transition durable across a transient pipe response loss.

    Windows error 233 can occur after Rust has already applied the command but
    before Python receives its response. Reconcile the authoritative native
    state first, then retry only when the transition did not take effect.
    """
    payload: dict[str, Any] = {"mode": mode}
    if owner_id is not None:
        payload["ownerId"] = owner_id
    if error_category:
        payload["errorCategory"] = error_category
    if visualizer_style is not None:
        payload["visualizerStyle"] = visualizer_style
    if visualizer_bar_count is not None:
        payload["visualizerBarCount"] = visualizer_bar_count
    response = _call_overlay_response("overlayShow", payload)
    if response.get("success") is True:
        return response
    status = _call_overlay_response("overlayStatus")
    if _overlay_state_matches(status, mode=mode, visible=True, owner_id=owner_id):
        return status
    return _call_overlay_response("overlayShow", payload)


def sync_overlay_visualizer_settings(
    *,
    style: str | None = None,
    bar_count: int | None = None,
) -> dict[str, Any] | None:
    """Push the active overlay visualizer style and bar count to the native shell."""
    global _last_synced_visualizer_settings
    if not _tauri_overlay_enabled():
        return None
    default_style, default_count = _configured_overlay_visualizer_settings()
    resolved_style = (
        str(style).strip().lower()
        if style is not None and str(style).strip().lower() in _VALID_VISUALIZER_STYLES
        else default_style
    )
    resolved_count = max(16, min(128, int(bar_count))) if bar_count is not None else default_count
    response = _call_overlay_response(
        "overlayPrepare",
        {
            "mode": "initializing",
            "visualizerStyle": resolved_style,
            "visualizerBarCount": resolved_count,
        },
    )
    if response.get("success") is True:
        _last_synced_visualizer_settings = (resolved_style, resolved_count)
    return response


def _hide_overlay(*, expected_owner_id: str | None = None) -> dict[str, Any]:
    """Hide once, then reconcile a response lost after native application."""

    payload = {"expectedOwnerId": expected_owner_id} if expected_owner_id is not None else None
    response = _call_overlay_response("overlayHide", payload, log_failure=False)
    if response.get("success") is True:
        return response
    status = _call_overlay_response("overlayStatus", log_failure=False)
    if _overlay_state_matches(status, mode="hidden", visible=False):
        return status
    retry = _call_overlay_response("overlayHide", payload, log_failure=False)
    if retry.get("success") is not True:
        logger.debug(
            "Tauri overlay command overlayHide failed after reconciliation: {} {}",
            retry.get("errorCode"),
            retry.get("fallbackReason"),
        )
    return retry


class _OverlayAudioLevelPump:
    """Coalesce RMS updates onto a low-rate native overlay fallback channel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._latest: float | None = None
        self._worker: threading.Thread | None = None

    def publish(self, rms: float) -> None:
        level = max(0.0, min(1.0, float(rms)))
        with self._lock:
            self._latest = level
            worker = self._worker
            if worker is None or not worker.is_alive():
                worker = threading.Thread(
                    target=self._run,
                    name="scriber-overlay-audio",
                    daemon=True,
                )
                self._worker = worker
                worker.start()
            self._wake.set()

    def _run(self) -> None:
        last_sent_at = 0.0
        last_sent_level: float | None = None
        while True:
            self._wake.wait()
            delay = _OVERLAY_AUDIO_INTERVAL_SECONDS - (time.monotonic() - last_sent_at)
            if delay > 0:
                time.sleep(delay)
            with self._lock:
                level = self._latest
                self._latest = None
                self._wake.clear()
            if level is None:
                continue
            if (
                last_sent_level is not None
                and abs(level - last_sent_level) < _OVERLAY_AUDIO_DELTA_EPSILON
                and not (level == 0.0 and last_sent_level > 0.0)
            ):
                continue
            _call_overlay_response(
                "overlayAudioLevel",
                {"rms": level},
                log_failure=False,
            )
            last_sent_level = level
            last_sent_at = time.monotonic()


_audio_level_pump = _OverlayAudioLevelPump()


class RecordingOverlay:
    """Overlay facade preserving the old Python overlay API."""

    def __init__(self, on_stop: Callable[[], None] | None = None):
        self._on_stop = on_stop

    def set_on_stop(self, on_stop: Callable[[], None] | None) -> None:
        self._on_stop = on_stop

    def start(self) -> dict[str, Any] | None:
        global _last_synced_visualizer_settings
        if _tauri_overlay_enabled():
            style, bar_count = _configured_overlay_visualizer_settings()
            response = _call_overlay_response(
                "overlayPrepare",
                {
                    "mode": "initializing",
                    "visualizerStyle": style,
                    "visualizerBarCount": bar_count,
                },
            )
            if response.get("success") is True:
                _last_synced_visualizer_settings = (style, bar_count)
            else:
                _call_overlay_response("overlayStatus")
            return response
        return None

    def stop(self) -> dict[str, Any] | None:
        if _tauri_overlay_enabled():
            return _hide_overlay()
        return None

    def show(self, *, owner_id: str | None = None) -> dict[str, Any] | None:
        global _last_synced_visualizer_settings
        if _tauri_overlay_enabled():
            style, bar_count = _configured_overlay_visualizer_settings()
            needs_sync = _last_synced_visualizer_settings != (style, bar_count)
            response = _show_overlay_mode(
                "recording",
                owner_id=owner_id,
                visualizer_style=style if needs_sync else None,
                visualizer_bar_count=bar_count if needs_sync else None,
            )
            if needs_sync and response.get("success") is True:
                _last_synced_visualizer_settings = (style, bar_count)
            return response
        return None

    def show_initializing(self, *, owner_id: str | None = None) -> dict[str, Any] | None:
        global _last_synced_visualizer_settings
        if _tauri_overlay_enabled():
            style, bar_count = _configured_overlay_visualizer_settings()
            needs_sync = _last_synced_visualizer_settings != (style, bar_count)
            response = _show_overlay_mode(
                "initializing",
                owner_id=owner_id,
                visualizer_style=style if needs_sync else None,
                visualizer_bar_count=bar_count if needs_sync else None,
            )
            if needs_sync and response.get("success") is True:
                _last_synced_visualizer_settings = (style, bar_count)
            return response
        return None

    def show_transcribing(self, *, owner_id: str | None = None) -> dict[str, Any] | None:
        if _tauri_overlay_enabled():
            return _show_overlay_mode("transcribing", owner_id=owner_id)
        return None

    def show_error(
        self,
        *,
        owner_id: str | None = None,
        error_category: str | None = None,
    ) -> dict[str, Any] | None:
        if _tauri_overlay_enabled():
            return _show_overlay_mode("error", owner_id=owner_id, error_category=error_category)
        return None

    def hide(self, *, expected_owner_id: str | None = None) -> dict[str, Any] | None:
        if _tauri_overlay_enabled():
            return _hide_overlay(expected_owner_id=expected_owner_id)
        return None

    def update_audio_level(self, rms: float) -> None:
        if _tauri_overlay_enabled():
            # WebSocket remains the primary 60 Hz path. This coalesced 20 Hz
            # native event is a resilient fallback while the overlay WebView is
            # connecting or recovering, and never blocks the audio reader.
            _audio_level_pump.publish(rms)


_overlay: RecordingOverlay | None = None


def get_overlay(on_stop: Callable[[], None] | None = None) -> RecordingOverlay:
    global _overlay
    if _overlay is None:
        _overlay = RecordingOverlay(on_stop=on_stop)
        _overlay.start()
    elif on_stop is not None:
        _overlay.set_on_stop(on_stop)
    return _overlay


def show_recording_overlay(*, owner_id: str | None = None) -> dict[str, Any] | None:
    return get_overlay().show(owner_id=owner_id)


def show_initializing_overlay(*, owner_id: str | None = None) -> dict[str, Any] | None:
    return get_overlay().show_initializing(owner_id=owner_id)


def show_transcribing_overlay(*, owner_id: str | None = None) -> dict[str, Any] | None:
    if _overlay:
        return _overlay.show_transcribing(owner_id=owner_id)
    return None


def show_error_overlay(
    *,
    owner_id: str | None = None,
    error_category: str | None = None,
) -> dict[str, Any] | None:
    return get_overlay().show_error(owner_id=owner_id, error_category=error_category)


def hide_recording_overlay(*, expected_owner_id: str | None = None) -> dict[str, Any] | None:
    if _overlay:
        return _overlay.hide(expected_owner_id=expected_owner_id)
    return None


def update_overlay_audio(rms: float) -> None:
    if _overlay:
        _overlay.update_audio_level(rms)
