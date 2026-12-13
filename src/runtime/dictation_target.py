"""Transient, title-free foreground identity for one Live Mic gesture."""

from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from functools import cache
from typing import Literal, get_args

InsertionSkipReason = Literal[
    "target_unavailable", "target_changed", "clipboard_changed", "insertion_unconfirmed", "method_unsupported"
]
INSERTION_SKIP_REASONS = frozenset(get_args(InsertionSkipReason))


@dataclass(frozen=True, slots=True, repr=False)
class DictationTarget:
    process_id: int
    process_creation_time_100ns: int
    window_handle: int

    @classmethod
    def from_payload(cls, payload: object) -> DictationTarget:
        if not isinstance(payload, dict) or set(payload) != {"processId", "processCreationTime100ns", "windowHandle"}:
            raise ValueError("Invalid dictation target")
        for key, bits in (("processId", 32), ("processCreationTime100ns", 64), ("windowHandle", 64)):
            if type(payload[key]) is not int or not 0 < payload[key] < 2**bits:
                raise ValueError("Invalid dictation target")
        return cls(payload["processId"], payload["processCreationTime100ns"], payload["windowHandle"])


@cache
def _windows_apis():
    # Private wrappers avoid changing signatures on shared ctypes.windll APIs.
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return user32, kernel32


def capture_dictation_target() -> DictationTarget | None:
    """Capture only a stable foreign window. Never consult a window title."""
    if sys.platform != "win32":
        return None
    try:
        user32, kernel32 = _windows_apis()
        hwnd = user32.GetForegroundWindow()
        process = wintypes.DWORD()
        if not hwnd or not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process)):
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
        return DictationTarget(pid, creation_time, int(hwnd))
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
    is_revoked: Callable[[], bool] | None = field(default=None, compare=False)

    def skip(self, reason: InsertionSkipReason) -> None:
        if self.reason is None:
            self.reason = "insertion_unconfirmed" if self.delivered else reason

    def allows(self) -> bool:
        if self.reason is not None:
            return False
        if self.target is None:
            self.skip("target_unavailable")
            return False
        current = capture_dictation_target()
        # A failed recording can already be visible (and deleted) while an
        # ordered worker, Office or the delayed clipboard reader is waiting.
        if self.is_revoked is not None and self.is_revoked():
            self.skip("insertion_unconfirmed")
            return False
        if current != self.target:
            self.skip("target_changed" if current is not None else "target_unavailable")
            return False
        return True
