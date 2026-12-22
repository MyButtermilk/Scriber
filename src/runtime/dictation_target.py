"""Transient, title-free foreground identity for one Live Mic gesture."""

from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from functools import cache
from threading import Lock
from time import monotonic, sleep
from typing import Literal, get_args

from src.runtime.windows_editor import editor_api, thread_focus

InsertionSkipReason = Literal[
    "target_unavailable", "target_changed", "clipboard_changed", "insertion_unconfirmed", "method_unsupported"
]
INSERTION_SKIP_REASONS = frozenset(get_args(InsertionSkipReason))
# A closing menu or window switch can leave no focused editor for a moment.
_TARGET_SETTLE_SECONDS = 0.25


@dataclass(frozen=True, slots=True, repr=False)
class DictationTarget:
    process_id: int
    process_creation_time_100ns: int
    window_handle: int
    focus_handle: int | None = None

    @classmethod
    def from_payload(cls, payload: object) -> DictationTarget:
        if not isinstance(payload, dict) or payload.keys() - {"focusHandle"} != {
            "processId",
            "processCreationTime100ns",
            "windowHandle",
        }:
            raise ValueError("Invalid dictation target")
        for key in payload:
            bits = 32 if key == "processId" else 64
            if type(payload[key]) is not int or not 0 < payload[key] < 2**bits:
                raise ValueError("Invalid dictation target")
        return cls(
            payload["processId"],
            payload["processCreationTime100ns"],
            payload["windowHandle"],
            payload.get("focusHandle"),
        )

    def matches(self, current: DictationTarget | None) -> bool:
        # Older clients have only the root identity. Never discard a known focus.
        return current is not None and (
            self.window_handle == current.window_handle
            and self.process_id == current.process_id
            and self.process_creation_time_100ns == current.process_creation_time_100ns
            and (self.focus_handle is None or self.focus_handle == current.focus_handle)
        )


@cache
def _windows_apis():
    # Private wrappers avoid changing signatures on shared ctypes.windll APIs.
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return editor_api(), kernel32


def capture_dictation_target() -> DictationTarget | None:
    """Capture only a stable foreign window. Never consult a window title."""
    if sys.platform != "win32":
        return None
    try:
        user32, kernel32 = _windows_apis()
        hwnd = user32.GetForegroundWindow()
        process = wintypes.DWORD()
        if not hwnd:
            return None
        tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process))
        focus = thread_focus(user32, hwnd, tid)
        if focus is None:
            return None
        pid = process.value
        if not pid or pid == os.getpid():
            return None
        if os.getenv("SCRIBER_RUNTIME_MODE", "").strip().lower() == "tauri-supervised" and pid == os.getppid():
            return None
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            created = wintypes.FILETIME()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(wintypes.FILETIME()),
                ctypes.byref(wintypes.FILETIME()),
                ctypes.byref(wintypes.FILETIME()),
            ):
                return None
            creation_time = (created.dwHighDateTime << 32) | created.dwLowDateTime
        finally:
            kernel32.CloseHandle(handle)
        if (
            not creation_time
            or not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process))
            or process.value != pid
            or user32.GetForegroundWindow() != hwnd
        ):
            return None
        return DictationTarget(pid, creation_time, int(hwnd), focus)
    except Exception:
        return None


@dataclass(slots=True, repr=False)
class DictationInsertion:
    """Shared only by this session's ordered injector, including late finals.

    A missing target must never be treated like an absent guard. After the
    first missed final, further automatic insertion could produce a broken
    sentence even if the original window returns to the foreground.
    """

    target: DictationTarget | None
    delivered: bool = False
    reason: InsertionSkipReason | None = None
    # A fixed diagnostic label. Never a title, handle, process or any text.
    detail: str = ""
    is_revoked: Callable[[], bool] | None = field(default=None, compare=False)
    _target_fixed: bool = field(default=False, init=False)
    _target_lock: Lock = field(default_factory=Lock, init=False, compare=False)

    def bind_stop(self, target: DictationTarget | None) -> None:
        """Only the first accepted stop can choose a destination, before any handoff."""
        with self._target_lock:
            if self._target_fixed or self.delivered or self.reason is not None:
                return
            self.target = target
            self._target_fixed = True

    def skip(self, reason: InsertionSkipReason, detail: str = "") -> None:
        if self.reason is None:
            self.reason = "insertion_unconfirmed" if self.delivered else reason
            self.detail = detail

    def settle(self) -> None:
        """Before the first write only, ride out a brief loss of the chosen editor.

        This never picks another target. A lasting change still ends in allows().
        """
        with self._target_lock:
            self._target_fixed = True
        deadline = monotonic() + _TARGET_SETTLE_SECONDS
        while (
            self.target is not None
            and self.reason is None
            and not (self.is_revoked is not None and self.is_revoked())
            and not self.target.matches(capture_dictation_target())
            and monotonic() < deadline
        ):
            sleep(0.01)

    def allows(self) -> bool:
        # Emergency drains can begin on the injection worker without a stop gesture.
        if not self._target_fixed:
            with self._target_lock:
                self._target_fixed = True
        if self.reason is not None:
            return False
        if self.target is None:
            self.skip("target_unavailable", "no_editor_at_stop")
            return False
        current = capture_dictation_target()
        # A failed recording can already be visible (and deleted) while an
        # ordered worker, Office or the delayed clipboard reader is waiting.
        if self.is_revoked is not None and self.is_revoked():
            self.skip("insertion_unconfirmed", "revoked")
            return False
        if not self.target.matches(current):
            if current is None:
                self.skip("target_unavailable", "no_focused_editor")
            else:
                same_window = self.target.window_handle == current.window_handle
                self.skip("target_changed", "control_changed" if same_window else "window_changed")
            return False
        return True
