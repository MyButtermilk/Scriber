"""Targeted Windows text delivery and shared, title-free editor focus checks."""

from __future__ import annotations

import ctypes
import sys
import time
from collections.abc import Callable, Iterator
from ctypes import wintypes
from enum import Enum
from functools import cache
from typing import TYPE_CHECKING

from loguru import logger

from src.core.logging_setup import emit_event

if TYPE_CHECKING:
    from src.runtime.dictation_target import DictationInsertion

_WM_CHAR = 0x0102
_WM_PASTE = 0x0302
_SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT = 0x0001 | 0x0002 | 0x0020
_MESSAGE_TIMEOUT_MS = 200
# One target check and one confirmation cover this many characters.
_CHARACTER_BLOCK = 32
_BLOCK_TIMEOUT_MS = 1000
_CHROMIUM_HOST = "Chrome_WidgetWin_1"
_CONSOLE_HOST = "ConsoleWindowClass"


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
        ("SendNotifyMessageW", [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t], wintypes.BOOL),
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
    if not tid:
        return None
    # Windows reports the client program's thread for a classic console window.
    # That thread has no input queue, so ask for the foreground queue instead.
    if not api.GetGUIThreadInfo(tid, ctypes.byref(info)) and not api.GetGUIThreadInfo(0, ctypes.byref(info)):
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


def single_line_for_console(text: str, guard: DictationInsertion) -> str:
    """A pasted line break would run the dictation as a command in a classic console."""
    target = guard.target
    if target is None or window_class(editor_api(), target.window_handle) != _CONSOLE_HOST:
        return text
    return " ".join(text.split()) + (" " if text[-1:].isspace() else "")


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


def character_blocks(units: memoryview) -> Iterator[memoryview]:
    """Split text into bounded blocks without separating a surrogate pair."""
    start = 0
    while start < len(units):
        end = min(start + _CHARACTER_BLOCK, len(units))
        if end < len(units) and 0xD800 <= units[end - 1] <= 0xDBFF:
            end += 1
        yield units[start:end]
        start = end


def send_character_block(api, hwnd: int, units: memoryview) -> bool:
    """Send one block and return only after the window has handled all of it.

    Windows handles sent messages in order, and before posted ones. The last
    character is therefore acknowledged after every earlier one. A block of
    posted characters with a synchronous WM_NULL would not prove that.
    """
    for unit in units[:-1]:
        if not api.SendNotifyMessageW(hwnd, _WM_CHAR, unit, 1):
            return False
    return send_character(api, hwnd, units[-1], timeout_ms=_BLOCK_TIMEOUT_MS)


def send_character(api, hwnd: int, unit: int, *, timeout_ms: int = _MESSAGE_TIMEOUT_MS) -> bool:
    """Deliver one printable UTF-16 unit only to the caller's verified HWND."""
    result = ctypes.c_size_t()
    return bool(
        api.SendMessageTimeoutW(
            hwnd, _WM_CHAR, unit, 1, _SMTO_BLOCK_ABORTIFHUNG_ERRORONEXIT, timeout_ms, ctypes.byref(result)
        )
    )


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
        for block in character_blocks(units):
            if _browser_focus(api, root, target.process_id) != focus or not guard.allows():
                guard.skip("target_changed")
                outcome = DirectInsertOutcome.CANCELLED
                return outcome
            # A later focus loss is now a partial write, never a clean skip.
            guard.delivered = True
            if not send_character_block(api, root, block):
                return outcome
        on_marker("paste")
        outcome = DirectInsertOutcome.INSERTED
        return outcome
    except OSError:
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
