"""Targeted Windows text delivery and shared, title-free editor focus checks."""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from ctypes import wintypes
from enum import Enum
from functools import cache
from typing import TYPE_CHECKING

from loguru import logger

from src.core.logging_setup import emit_event

if TYPE_CHECKING:
    from src.runtime.dictation_target import DictationInsertion

_WM_NULL = 0x0000
_WM_CHAR = 0x0102
_WM_PASTE = 0x0302
_SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT = 0x0001 | 0x0002 | 0x0020
_MESSAGE_TIMEOUT_MS = 200
_CHAR_CHUNK_SIZE = 32
_CHROMIUM_HOST = "Chrome_WidgetWin_1"


class DirectInsertOutcome(Enum):
    UNAVAILABLE = "unavailable"
    CANCELLED = "cancelled"
    INSERTED = "inserted"
    UNCERTAIN = "uncertain"


class _GUIThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


@cache
def editor_api():
    api = ctypes.WinDLL("user32", use_last_error=True)
    for name, args, result in (
        ("GetForegroundWindow", [], wintypes.HWND),
        ("GetWindowThreadProcessId", [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
        ("GetGUIThreadInfo", [wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo)], wintypes.BOOL),
        ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("GetWindowLongW", [wintypes.HWND, ctypes.c_int], wintypes.LONG),
        ("GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
        ("PostMessageW", [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t], wintypes.BOOL),
        (
            "SendMessageTimeoutW",
            [
                wintypes.HWND,
                wintypes.UINT,
                ctypes.c_size_t,
                ctypes.c_ssize_t,
                wintypes.UINT,
                wintypes.UINT,
                ctypes.POINTER(ctypes.c_size_t),
            ],
            ctypes.c_ssize_t,
        ),
    ):
        function = getattr(api, name)
        function.argtypes, function.restype = args, result
    return api


def window_class(api, hwnd: int) -> str:
    name = ctypes.create_unicode_buffer(128)
    api.GetClassNameW(hwnd, name, len(name))
    return name.value


def thread_focus(api, root: int, tid: int) -> int | None:
    """Return the focused HWND only while this root owns an ordinary input surface."""
    info = _GUIThreadInfo(cbSize=ctypes.sizeof(_GUIThreadInfo))
    if not tid or not api.GetGUIThreadInfo(tid, ctypes.byref(info)):
        return None
    # Moving, sizing and menu loops must not type through to a background editor.
    if info.flags & 0x1E or not info.hwndFocus or api.GetAncestor(info.hwndFocus, 2) != root:
        return None
    return int(info.hwndFocus)


def focused_control(api, root: int) -> tuple[int, int] | None:
    pid = wintypes.DWORD()
    tid = api.GetWindowThreadProcessId(root, ctypes.byref(pid))
    focus = thread_focus(api, root, tid)
    return (focus, int(pid.value)) if focus is not None else None


def standard_edit_paste_target(guard: DictationInsertion) -> int | None:
    """Only address a native, writable Edit in the stop owner's process."""
    target = guard.target
    if sys.platform != "win32" or not target or not target.focus_handle:
        return None
    focus = target.focus_handle
    api = editor_api()
    if window_class(api, focus).lower() != "edit":
        return None
    pid = wintypes.DWORD()
    if not api.GetWindowThreadProcessId(focus, ctypes.byref(pid)) or pid.value != target.process_id:
        return None
    style = api.GetWindowLongW(focus, -16)  # GWL_STYLE
    # Keep the existing shortcut for password, read-only, numeric and disabled fields.
    if not style or style & (0x0020 | 0x0800 | 0x2000 | 0x08000000):
        return None
    return focus


def send_edit_paste(focus: int) -> None:
    """Send no text in the message. The guarded clipboard must still render it."""
    result = ctypes.c_size_t()
    if not editor_api().SendMessageTimeoutW(
        focus, _WM_PASTE, 0, 0, _SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT, _MESSAGE_TIMEOUT_MS, ctypes.byref(result)
    ):
        # A timed-out recipient may already have consumed the text. Never retry.
        raise OSError("editPasteDispatchUncertain")


def _browser_focus(api, root: int, process_id: int) -> int | None:
    control = focused_control(api, root)
    if not control or control[1] != process_id:
        return None
    focus = control[0]
    if focus != root:
        pid = wintypes.DWORD()
        if not api.GetWindowThreadProcessId(focus, ctypes.byref(pid)) or pid.value != process_id:
            return None
        if window_class(api, focus) != "Chrome_RenderWidgetHostHWND":
            return None
    return focus


def printable_units(text: str) -> memoryview:
    # Never inject Return, Tab or other commands into a chat or comment.
    # A Unicode line separator is printable and cannot submit the draft.
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\u2028").replace("\t", "    ")
    printable = "".join(c for c in text if ord(c) >= 32 and not 127 <= ord(c) < 160)
    return memoryview(printable.encode("utf-16-le")).cast("H")


def _surrogate_safe_chunks(
    units: memoryview | Sequence[int],
    chunk_size: int = _CHAR_CHUNK_SIZE,
) -> Iterator[memoryview | Sequence[int]]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    total = len(units)
    start = 0
    while start < total:
        end = min(start + chunk_size, total)
        if end < total and 0xD800 <= units[end - 1] <= 0xDBFF:
            end += 1
        yield units[start:end]
        start = end


def send_character_chunks(
    api,
    hwnd: int,
    units: memoryview | Sequence[int],
    *,
    is_ready: Callable[[], bool],
    on_first_dispatch: Callable[[], None] | None = None,
    on_chunk_ack: Callable[[], None] | None = None,
    chunk_size: int = _CHAR_CHUNK_SIZE,
) -> DirectInsertOutcome:
    """Deliver printable UTF-16 units in surrogate-safe WM_CHAR chunks."""
    dispatched = False
    result = ctypes.c_size_t()
    for chunk in _surrogate_safe_chunks(units, chunk_size):
        if not is_ready():
            return DirectInsertOutcome.UNCERTAIN if dispatched else DirectInsertOutcome.CANCELLED
        for unit in chunk:
            if not api.PostMessageW(hwnd, _WM_CHAR, unit, 1):
                return DirectInsertOutcome.UNCERTAIN
            if not dispatched:
                dispatched = True
                if on_first_dispatch is not None:
                    on_first_dispatch()
        if not api.SendMessageTimeoutW(
            hwnd, _WM_NULL, 0, 0, _SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT, _MESSAGE_TIMEOUT_MS, ctypes.byref(result)
        ):
            return DirectInsertOutcome.UNCERTAIN
        if on_chunk_ack is not None:
            on_chunk_ack()
    return DirectInsertOutcome.INSERTED


def try_insert_chromium_text(
    text: str,
    guard: DictationInsertion,
    *,
    on_marker: Callable[[str], None],
) -> DirectInsertOutcome:
    """Chromium may read with OpenClipboard(NULL) on a worker thread.

    Do not give an anonymous reader the transcript. Address printable WM_CHAR
    messages to the verified Chromium host instead. Never retry a partial write.
    """
    target = guard.target
    if sys.platform != "win32" or target is None:
        return DirectInsertOutcome.UNAVAILABLE
    api = editor_api()
    root = target.window_handle
    if window_class(api, root) != _CHROMIUM_HOST:
        return DirectInsertOutcome.UNAVAILABLE

    started = time.monotonic()
    outcome = DirectInsertOutcome.UNCERTAIN
    try:
        focus = _browser_focus(api, root, target.process_id)
        if focus is None:
            guard.skip("target_unavailable")
            outcome = DirectInsertOutcome.CANCELLED
            return outcome
        units = printable_units(text)
        if not units:
            return outcome
        on_marker("injection_target_validated")
        on_marker("paste_requested")

        def mark_delivered() -> None:
            # A later focus loss is now a partial write, never a clean skip.
            guard.delivered = True

        outcome = send_character_chunks(
            api,
            root,
            units,
            is_ready=lambda: _browser_focus(api, root, target.process_id) == focus and guard.allows(),
            on_first_dispatch=mark_delivered,
        )
        if outcome is DirectInsertOutcome.CANCELLED:
            guard.skip("target_changed")
            return outcome
        if outcome is not DirectInsertOutcome.INSERTED:
            guard.skip("insertion_unconfirmed")
            return outcome
        on_marker("paste")
        return outcome
    except OSError:
        guard.skip("insertion_unconfirmed")
        return outcome
    finally:
        emit_event(
            logger,
            "Direct window text delivery finished",
            level="DEBUG",
            event="injector.window.complete",
            workflow="live_mic",
            stage="text_injection",
            duration_ms=round((time.monotonic() - started) * 1000, 3),
            outcome=outcome.value,
            meta={"restore_mode": "clipboardUntouched"},
        )
