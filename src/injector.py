import asyncio
import ctypes
import functools
import math
import os
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InterimTranscriptionFrame,
    StartFrame,
    StopFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from src.config import Config
from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.dictation_target import DictationInsertion
from src.runtime.office_text_insert import prepare_office_insert, try_insert_office_text
from src.runtime.shell_ipc import call_shell_ipc, record_command_diagnostic
from src.runtime.windows_clipboard_lease import CLIPBOARD_OPEN_ATTEMPTS, WindowsClipboardLease
from src.runtime.windows_editor import (
    DirectInsertOutcome,
    send_edit_paste,
    single_line_for_console,
    standard_edit_paste_target,
    try_insert_chromium_text,
)

HAS_GUI = not (sys.platform.startswith("linux") and "DISPLAY" not in os.environ)
pyautogui = None
keyboard = None
_GUI_MODULES_LOCK = threading.Lock()
_GUI_IMPORT_ATTEMPTED = False
_CLIPBOARD_PASTE_LOCK = threading.Lock()
_CLIPBOARD_API_LOCK = threading.RLock()
_ACTIVE_CLIPBOARD_LEASE: WindowsClipboardLease | None = None
_TEXT_INJECTION_EXECUTOR: ThreadPoolExecutor | None = None
_TEXT_INJECTION_EXECUTOR_LOCK = threading.Lock()


def _serialize_clipboard_access(function):
    """Protect ownerless Win32 fallback calls from same-process reentrancy."""

    @functools.wraps(function)
    def synchronized(*args, **kwargs):
        with _CLIPBOARD_API_LOCK:
            return function(*args, **kwargs)

    return synchronized


def _ensure_gui_modules() -> bool:
    """Load legacy GUI fallbacks only when text is actually injected.

    Live Mic constructs TextInjector at recording start, but normally does not
    need pyautogui/keyboard until final text is pasted. Importing both eagerly
    delayed the first microphone start and retained their dependency graph even
    when the native clipboard/SendInput paths were sufficient.
    """

    global HAS_GUI, _GUI_IMPORT_ATTEMPTED, keyboard, pyautogui
    if not HAS_GUI:
        return False
    if pyautogui is not None and keyboard is not None:
        return True
    with _GUI_MODULES_LOCK:
        if pyautogui is not None and keyboard is not None:
            return True
        if _GUI_IMPORT_ATTEMPTED:
            return pyautogui is not None or keyboard is not None
        _GUI_IMPORT_ATTEMPTED = True
        import_errors: list[str] = []
        if pyautogui is None:
            try:
                import pyautogui as pyautogui_module

                pyautogui = pyautogui_module
            except (ImportError, KeyError, OSError) as exc:
                import_errors.append(f"pyautogui:{type(exc).__name__}")
        if keyboard is None:
            try:
                import keyboard as keyboard_module

                keyboard = keyboard_module
            except (ImportError, KeyError, OSError) as exc:
                import_errors.append(f"keyboard:{type(exc).__name__}")
        if import_errors:
            logger.warning(f"Some legacy GUI injection fallbacks are unavailable ({', '.join(import_errors)})")
        if pyautogui is None and keyboard is None:
            HAS_GUI = False
            return False
        return True


class _ClipboardAccessFailed:
    pass


_CLIPBOARD_ACCESS_FAILED = _ClipboardAccessFailed()


class _ClipboardUnusable(Exception):
    """The clipboard could not be saved or taken over. Nothing was dispatched."""


def _refuse_clipboard_snapshot(cause: str) -> _ClipboardAccessFailed:
    logger.warning("Clipboard cannot be saved; refusing to overwrite it ({})", cause)
    return _CLIPBOARD_ACCESS_FAILED


_CLIPBOARD_SNAPSHOT_CACHE_MAX_BYTES = 4 * 1024 * 1024
_CLIPBOARD_SNAPSHOT_CACHE_TTL_SECONDS = 30.0
_CLIPBOARD_SNAPSHOT_CACHE_LOCK = threading.Lock()
_CLIPBOARD_SNAPSHOT_CACHE_TIMER: threading.Timer | None = None
_SNAPSHOT_API_SIGNATURE_KEY: tuple[int, int] | None = None


@dataclass
class _ClipboardFormatSnapshot:
    format_id: int
    data: bytes


@dataclass
class _ClipboardSnapshot:
    formats: list[_ClipboardFormatSnapshot]
    unsupported_format_count: int = 0
    total_bytes: int = 0
    sequence_number: int | None = None


@dataclass(frozen=True)
class _CachedClipboardSnapshot:
    sequence_number: int
    api_id: int
    formats: tuple[_ClipboardFormatSnapshot, ...]
    unsupported_format_count: int
    total_bytes: int
    expires_at: float


_CLIPBOARD_SNAPSHOT_CACHE: _CachedClipboardSnapshot | None = None


def _current_clipboard_api_id() -> int:
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll is not None else None
    return id(user32) if user32 is not None else 0


def _clear_clipboard_snapshot_cache() -> None:
    global _CLIPBOARD_SNAPSHOT_CACHE, _CLIPBOARD_SNAPSHOT_CACHE_TIMER
    with _CLIPBOARD_SNAPSHOT_CACHE_LOCK:
        _CLIPBOARD_SNAPSHOT_CACHE = None
        timer = _CLIPBOARD_SNAPSHOT_CACHE_TIMER
        _CLIPBOARD_SNAPSHOT_CACHE_TIMER = None
    if timer is not None:
        timer.cancel()


def _expire_clipboard_snapshot_cache(expected: _CachedClipboardSnapshot) -> None:
    global _CLIPBOARD_SNAPSHOT_CACHE, _CLIPBOARD_SNAPSHOT_CACHE_TIMER
    with _CLIPBOARD_SNAPSHOT_CACHE_LOCK:
        if _CLIPBOARD_SNAPSHOT_CACHE is expected:
            _CLIPBOARD_SNAPSHOT_CACHE = None
            _CLIPBOARD_SNAPSHOT_CACHE_TIMER = None


def _get_cached_clipboard_snapshot(sequence_number: int | None) -> _ClipboardSnapshot | None:
    global _CLIPBOARD_SNAPSHOT_CACHE, _CLIPBOARD_SNAPSHOT_CACHE_TIMER
    if sequence_number is None or sequence_number <= 0:
        return None
    api_id = _current_clipboard_api_id()
    now = time.monotonic()
    stale_timer: threading.Timer | None = None
    with _CLIPBOARD_SNAPSHOT_CACHE_LOCK:
        cached = _CLIPBOARD_SNAPSHOT_CACHE
        if cached is None:
            return None
        if now >= cached.expires_at:
            _CLIPBOARD_SNAPSHOT_CACHE = None
            stale_timer = _CLIPBOARD_SNAPSHOT_CACHE_TIMER
            _CLIPBOARD_SNAPSHOT_CACHE_TIMER = None
            cached = None
        elif cached.sequence_number != sequence_number or cached.api_id != api_id:
            return None
    if stale_timer is not None:
        stale_timer.cancel()
    if cached is None:
        return None
    return _ClipboardSnapshot(
        formats=list(cached.formats),
        unsupported_format_count=cached.unsupported_format_count,
        total_bytes=cached.total_bytes,
        sequence_number=cached.sequence_number,
    )


def _store_clipboard_snapshot_cache(
    snapshot: _ClipboardSnapshot,
    *,
    sequence_number: int | None = None,
    unsupported_format_count: int | None = None,
) -> None:
    global _CLIPBOARD_SNAPSHOT_CACHE, _CLIPBOARD_SNAPSHOT_CACHE_TIMER
    seq = snapshot.sequence_number if sequence_number is None else sequence_number
    total_bytes = snapshot.total_bytes or sum(len(item.data) for item in snapshot.formats)
    if seq is None or seq <= 0 or total_bytes > _CLIPBOARD_SNAPSHOT_CACHE_MAX_BYTES:
        _clear_clipboard_snapshot_cache()
        return
    entry = _CachedClipboardSnapshot(
        sequence_number=seq,
        api_id=_current_clipboard_api_id(),
        formats=tuple(snapshot.formats),
        unsupported_format_count=(
            snapshot.unsupported_format_count if unsupported_format_count is None else unsupported_format_count
        ),
        total_bytes=total_bytes,
        expires_at=time.monotonic() + _CLIPBOARD_SNAPSHOT_CACHE_TTL_SECONDS,
    )
    timer: threading.Timer | None = None
    if total_bytes > 0:
        timer = threading.Timer(
            _CLIPBOARD_SNAPSHOT_CACHE_TTL_SECONDS,
            _expire_clipboard_snapshot_cache,
            args=(entry,),
        )
        timer.daemon = True
    with _CLIPBOARD_SNAPSHOT_CACHE_LOCK:
        previous_timer = _CLIPBOARD_SNAPSHOT_CACHE_TIMER
        _CLIPBOARD_SNAPSHOT_CACHE = entry
        _CLIPBOARD_SNAPSHOT_CACHE_TIMER = timer
    if previous_timer is not None:
        previous_timer.cancel()
    if timer is not None:
        timer.start()


def _configure_windows_clipboard_snapshot_api(user32: Any, kernel32: Any) -> None:
    global _SNAPSHOT_API_SIGNATURE_KEY
    key = (id(user32), id(kernel32))
    if key == _SNAPSHOT_API_SIGNATURE_KEY and getattr(user32.OpenClipboard, "argtypes", None) is not None:
        return
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    _SNAPSHOT_API_SIGNATURE_KEY = key


@dataclass(frozen=True)
class InjectionTargetGuard:
    """Immutable identity for a text-injection destination.

    The legacy title contract is reserved for explicit benchmarks and
    standalone injectors. Installed replays additionally bind the exact target
    process generation so a recycled PID or same-title foreground window can
    never receive the fixture text.
    """

    title: str
    process_id: int | None = None
    process_creation_time_100ns: int | None = None
    window_handle: int | None = None

    def __post_init__(self) -> None:
        title = str(self.title or "").strip()
        object.__setattr__(self, "title", title)
        has_pid = self.process_id is not None
        has_creation = self.process_creation_time_100ns is not None
        if has_pid != has_creation:
            raise ValueError("InjectionTargetGuard requires process_id and process_creation_time_100ns together")
        if has_pid:
            if not title:
                raise ValueError("A process-bound InjectionTargetGuard requires a title")
            for field_name, value in (
                ("process_id", self.process_id),
                ("process_creation_time_100ns", self.process_creation_time_100ns),
            ):
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    raise ValueError(f"InjectionTargetGuard {field_name} must be a positive integer")
        if self.window_handle is not None:
            if not has_pid:
                raise ValueError("InjectionTargetGuard window_handle requires a complete process generation")
            if (
                isinstance(self.window_handle, bool)
                or not isinstance(self.window_handle, int)
                or self.window_handle <= 0
            ):
                raise ValueError("InjectionTargetGuard window_handle must be a positive integer")


@dataclass(frozen=True)
class _ForegroundTargetSnapshot:
    title: str
    process_id: int
    process_creation_time_100ns: int | None
    window_handle: int


# A 4K screenshot already takes over 64 MiB as CF_DIB plus CF_DIBV5.
_MAX_CLIPBOARD_SNAPSHOT_BYTES = 256 * 1024 * 1024
_MAX_CLIPBOARD_SNAPSHOT_FORMATS = 64

# Only these standard clipboard formats are HGLOBAL-backed and safe to copy
# with GlobalSize/GlobalLock. Formats such as CF_BITMAP and CF_ENHMETAFILE
# return GDI handles; treating them like HGLOBAL can crash the process.
_RESTORABLE_STANDARD_CLIPBOARD_FORMATS = {
    1,  # CF_TEXT
    7,  # CF_OEMTEXT
    8,  # CF_DIB
    13,  # CF_UNICODETEXT
    15,  # CF_HDROP
    16,  # CF_LOCALE
    17,  # CF_DIBV5
}

# RegisterClipboardFormatW returns values in this range. Windows requires data
# published under registered formats (for example Chromium's HTML/source
# metadata and Rich Text Format) to be backed by movable global memory, so it
# is safe to copy them with GlobalSize/GlobalLock and restore the raw bytes
# under the same format id. Private and predefined handle formats remain
# excluded unless they are explicitly allowlisted above.
_REGISTERED_CLIPBOARD_FORMAT_FIRST = 0xC000
_REGISTERED_CLIPBOARD_FORMAT_LAST = 0xFFFF


def _windows_clipboard_format_is_restorable(format_id: int) -> bool:
    normalized = int(format_id)
    return (
        normalized in _RESTORABLE_STANDARD_CLIPBOARD_FORMATS
        or _REGISTERED_CLIPBOARD_FORMAT_FIRST <= normalized <= _REGISTERED_CLIPBOARD_FORMAT_LAST
    )


def _set_ctypes_signature(
    func: object | None,
    *,
    argtypes: list[object] | None = None,
    restype: object | None = None,
) -> None:
    if func is None:
        return
    try:
        if argtypes is not None:
            func.argtypes = argtypes
        if restype is not None:
            func.restype = restype
    except Exception:
        pass


def _configure_windows_clipboard_api(user32: object, kernel32: object) -> None:
    _set_ctypes_signature(
        getattr(user32, "OpenClipboard", None),
        argtypes=[wintypes.HWND],
        restype=wintypes.BOOL,
    )
    _set_ctypes_signature(getattr(user32, "CloseClipboard", None), restype=wintypes.BOOL)
    _set_ctypes_signature(getattr(user32, "EmptyClipboard", None), restype=wintypes.BOOL)
    _set_ctypes_signature(
        getattr(user32, "IsClipboardFormatAvailable", None),
        argtypes=[wintypes.UINT],
        restype=wintypes.BOOL,
    )
    _set_ctypes_signature(
        getattr(user32, "GetClipboardData", None),
        argtypes=[wintypes.UINT],
        restype=wintypes.HANDLE,
    )
    _set_ctypes_signature(
        getattr(user32, "SetClipboardData", None),
        argtypes=[wintypes.UINT, wintypes.HANDLE],
        restype=wintypes.HANDLE,
    )
    _set_ctypes_signature(
        getattr(kernel32, "GlobalAlloc", None),
        argtypes=[wintypes.UINT, ctypes.c_size_t],
        restype=wintypes.HGLOBAL,
    )
    _set_ctypes_signature(
        getattr(kernel32, "GlobalSize", None),
        argtypes=[wintypes.HGLOBAL],
        restype=ctypes.c_size_t,
    )
    _set_ctypes_signature(
        getattr(kernel32, "GlobalLock", None),
        argtypes=[wintypes.HGLOBAL],
        restype=wintypes.LPVOID,
    )
    _set_ctypes_signature(
        getattr(kernel32, "GlobalUnlock", None),
        argtypes=[wintypes.HGLOBAL],
        restype=wintypes.BOOL,
    )
    _set_ctypes_signature(
        getattr(kernel32, "GlobalFree", None),
        argtypes=[wintypes.HGLOBAL],
        restype=wintypes.HGLOBAL,
    )


# =============================================================================
# SendInput API for instant keystroke injection (Windows only)
# =============================================================================

# Windows input event constants
INPUT_KEYBOARD = 1
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002
_FOREIGN_PASTE_MODIFIERS = (0x10, 0x12, 0x5B, 0x5C)  # Shift, Alt, left and right Win
_HOTKEY_RELEASE_SECONDS = 0.5


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class INPUT(ctypes.Structure):
    class _INPUT_UNION(ctypes.Union):
        # ctypes reads _fields_ at class creation; it must stay a plain list.
        # INPUT's ABI includes the larger mouse member even for keyboard-only
        # dispatch. Without it SendInput rejects cbSize on 64-bit Windows.
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]  # noqa: RUF012

    _anonymous_ = ("_input",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_input", _INPUT_UNION),
    ]


def _held_keys(user32: Any, keys: tuple[int, ...]) -> list[int]:
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = wintypes.SHORT
    return [key for key in keys if user32.GetAsyncKeyState(key) & 0x8000]


def _wait_for_hotkey_release() -> None:
    """Keys still held from the stop hotkey would turn Ctrl+V into another command."""
    user32 = ctypes.windll.user32
    deadline = time.monotonic() + _HOTKEY_RELEASE_SECONDS
    while _held_keys(user32, (0x11, *_FOREIGN_PASTE_MODIFIERS)) and time.monotonic() < deadline:
        time.sleep(0.005)


def _send_paste_shortcut(*, before_dispatch: Callable[[], bool] | None = None) -> None:
    """Dispatch one indivisible Ctrl+V chord with no legacy GUI import."""
    user32 = ctypes.windll.user32
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    control_held = bool(_held_keys(user32, (0x11,)))
    # Lift a modifier that is still down while Ctrl is held, so that releasing
    # Alt or Win on its own cannot open a menu or Start.
    lifted = [(key, KEYEVENTF_KEYUP) for key in _held_keys(user32, _FOREIGN_PASTE_MODIFIERS)]
    events = [*lifted, (0x56, 0), (0x56, KEYEVENTF_KEYUP)]
    if not control_held:
        events = [(0x11, 0), *events, (0x11, KEYEVENTF_KEYUP)]
    inputs = (INPUT * len(events))()
    for item, (virtual_key, flags) in zip(inputs, events, strict=True):
        item.type = INPUT_KEYBOARD
        item.ki.wVk = virtual_key
        item.ki.dwFlags = flags
    if before_dispatch is not None and not before_dispatch():
        return
    sent = int(user32.SendInput(len(inputs), inputs, ctypes.sizeof(INPUT)))
    if sent != len(inputs):
        # Release only synthetic downs that the accepted prefix left held.
        # This is key-up cleanup, never another V-down or paste attempt. A
        # control key held by the user was never added to our event batch.
        held: list[int] = []
        for virtual_key, flags in events[: max(0, sent)]:
            if flags & KEYEVENTF_KEYUP:
                if virtual_key in held:
                    held.remove(virtual_key)
            else:
                held.append(virtual_key)
        if held:
            releases = (INPUT * len(held))()
            for item, virtual_key in zip(releases, reversed(held), strict=True):
                item.type = INPUT_KEYBOARD
                item.ki.wVk = virtual_key
                item.ki.dwFlags = KEYEVENTF_KEYUP
            try:
                user32.SendInput(len(releases), releases, ctypes.sizeof(INPUT))
            except Exception:
                logger.debug("Incomplete paste key-up cleanup")
        # Partial input is terminal: callers must never retry this paste.
        raise OSError(f"pasteInputDispatchUncertain:{sent}/{len(inputs)}")


def _send_input_text(text: str) -> bool:
    """Batch Unicode keyboard events; target rendering still depends on its app."""
    if sys.platform != "win32":
        return False
    dispatch_started = False
    try:
        user32 = ctypes.windll.user32
        _set_ctypes_signature(
            user32.SendInput,
            argtypes=[wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int],
            restype=wintypes.UINT,
        )
        # wScan is a UTF-16 code unit, not a Python Unicode code point.
        encoded = text.encode("utf-16-le")
        inputs = []
        for offset in range(0, len(encoded), 2):
            code_unit = int.from_bytes(encoded[offset : offset + 2], "little")
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                item = INPUT(type=INPUT_KEYBOARD)
                item.ki = KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=flags, time=0, dwExtraInfo=None)
                inputs.append(item)
        if not inputs:
            return True
        input_array = (INPUT * len(inputs))(*inputs)
        dispatch_started = True
        sent = user32.SendInput(len(inputs), input_array, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            logger.warning(f"SendInput: sent {sent}/{len(inputs)} events")
            # A partial write is terminal; auto must not type it a second time.
            return sent > 0
        return True
    except Exception as exc:
        logger.debug(f"SendInput failed ({type(exc).__name__})")
        return dispatch_started


def _active_window_title() -> str:
    if not HAS_GUI or not _ensure_gui_modules() or not pyautogui:
        return ""
    try:
        return pyautogui.getActiveWindowTitle() or ""
    except Exception:
        return ""


def _expected_injection_target_title() -> str:
    configured = getattr(Config, "INJECT_TARGET_TITLE", "") or os.getenv(
        "SCRIBER_INJECT_TARGET_TITLE",
        "",
    )
    return str(configured or "").strip()


def _active_window_matches_expected_target(expected_title: str) -> bool:
    if not expected_title:
        return True
    return _active_window_title() == expected_title


def _active_foreground_target_snapshot() -> _ForegroundTargetSnapshot | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        _set_ctypes_signature(
            getattr(user32, "GetForegroundWindow", None),
            restype=wintypes.HWND,
        )
        _set_ctypes_signature(
            getattr(user32, "GetWindowThreadProcessId", None),
            argtypes=[wintypes.HWND, ctypes.POINTER(wintypes.DWORD)],
            restype=wintypes.DWORD,
        )
        _set_ctypes_signature(
            getattr(user32, "GetWindowTextLengthW", None),
            argtypes=[wintypes.HWND],
            restype=ctypes.c_int,
        )
        _set_ctypes_signature(
            getattr(user32, "GetWindowTextW", None),
            argtypes=[wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
            restype=ctypes.c_int,
        )
        _set_ctypes_signature(
            getattr(kernel32, "OpenProcess", None),
            argtypes=[wintypes.DWORD, wintypes.BOOL, wintypes.DWORD],
            restype=wintypes.HANDLE,
        )
        _set_ctypes_signature(
            getattr(kernel32, "GetProcessTimes", None),
            argtypes=[
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
                ctypes.POINTER(wintypes.FILETIME),
            ],
            restype=wintypes.BOOL,
        )
        _set_ctypes_signature(
            getattr(kernel32, "CloseHandle", None),
            argtypes=[wintypes.HANDLE],
            restype=wintypes.BOOL,
        )
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        hwnd_value = int(hwnd)

        title_length = max(0, int(user32.GetWindowTextLengthW(hwnd) or 0))
        title_buffer = ctypes.create_unicode_buffer(title_length + 1)
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        title = str(title_buffer.value or "")

        process_id = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id)):
            return None
        pid = int(process_id.value)
        if pid <= 0:
            return None

        process_query_limited_information = 0x1000
        handle = kernel32.OpenProcess(
            process_query_limited_information,
            False,
            pid,
        )
        creation_100ns: int | None = None
        if handle:
            try:
                creation = wintypes.FILETIME()
                exit_time = wintypes.FILETIME()
                kernel_time = wintypes.FILETIME()
                user_time = wintypes.FILETIME()
                if kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_time),
                    ctypes.byref(kernel_time),
                    ctypes.byref(user_time),
                ):
                    creation_100ns = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
            finally:
                kernel32.CloseHandle(handle)
        # Title and process identity must describe the same still-foreground
        # HWND. A focus change anywhere inside this snapshot fails closed.
        if int(user32.GetForegroundWindow() or 0) != hwnd_value:
            return None
        return _ForegroundTargetSnapshot(
            title=title,
            process_id=pid,
            process_creation_time_100ns=creation_100ns,
            window_handle=hwnd_value,
        )
    except Exception:
        return None


def _coerce_injection_target_guard(
    target: str | InjectionTargetGuard | None,
) -> InjectionTargetGuard | None:
    if isinstance(target, InjectionTargetGuard):
        return target
    title = str(target or "").strip()
    return InjectionTargetGuard(title=title) if title else None


def _foreground_target_guard_allows_dispatch(
    target: str | InjectionTargetGuard | None,
    *,
    phase: str,
    identity_only: bool = False,
) -> bool:
    guard = _coerce_injection_target_guard(target)
    if guard is None:
        return True
    expected_title = str(guard.title or "").strip()
    process_bound = guard.process_id is not None and guard.process_creation_time_100ns is not None
    if not process_bound:
        if identity_only:
            return True
        if not expected_title or _active_window_matches_expected_target(expected_title):
            return True
        logger.warning(f"Text injection skipped because foreground target title did not match (phase={phase})")
        return False

    snapshot = _active_foreground_target_snapshot()
    if snapshot is None:
        logger.warning(f"Text injection skipped because foreground target identity was unavailable (phase={phase})")
        return False
    if not identity_only and expected_title and snapshot.title != expected_title:
        logger.warning(f"Text injection skipped because foreground target title did not match (phase={phase})")
        return False
    if snapshot.process_id != int(guard.process_id):
        logger.warning(f"Text injection skipped because foreground target process did not match (phase={phase})")
        return False
    if snapshot.process_creation_time_100ns != int(guard.process_creation_time_100ns):
        logger.warning(f"Text injection skipped because foreground target generation did not match (phase={phase})")
        return False
    if guard.window_handle is not None and snapshot.window_handle != int(guard.window_handle):
        logger.warning(f"Text injection skipped because foreground target window did not match (phase={phase})")
        return False
    return True


def _is_slow_app(title: str) -> bool:
    """Check if the active window is a known slow app that needs special handling."""
    title_lower = title.lower()
    # Word/Outlook are slow with per-keystroke injection and need pre-paste delays
    return title_lower.endswith(" - word") or title_lower.endswith(" - outlook")


def _get_pre_delay_for_window() -> int:
    """
    Get the appropriate pre-paste delay for the active window.
    Returns 0 for most apps (fast), or configured delay for slow apps like Word/Outlook.
    """
    title = _active_window_title()
    if title and _is_slow_app(title):
        # Slow apps need the full configured delay
        return Config.PASTE_PRE_DELAY_MS
    # Fast path: no delay needed for most applications
    return 0


@_serialize_clipboard_access
def _windows_clipboard_get_text(
    *,
    retries: int = 5,
    delay_secs: float = 0.005,
) -> str | None | _ClipboardAccessFailed:
    """
    Get text from Windows clipboard with optimized retry loop.
    OPTIMIZED: Reduced from 10 retries @ 20ms to 5 retries @ 5ms (200ms -> 25ms worst case)
    """
    if sys.platform != "win32":
        return None

    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    _configure_windows_clipboard_api(user32, kernel32)

    for _ in range(retries):
        if not user32.OpenClipboard(None):
            time.sleep(delay_secs)
            continue
        try:
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return None
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return _CLIPBOARD_ACCESS_FAILED
            kernel32.GlobalLock.restype = wintypes.LPVOID
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return _CLIPBOARD_ACCESS_FAILED
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    logger.warning("Clipboard read access failed after retries")
    return _CLIPBOARD_ACCESS_FAILED


@_serialize_clipboard_access
def _windows_clipboard_set_text(text: str, *, retries: int = 5, delay_secs: float = 0.005) -> bool:
    """
    Set text to Windows clipboard with optimized retry loop.
    OPTIMIZED: Reduced from 10 retries @ 20ms to 5 retries @ 5ms (200ms -> 25ms worst case)
    """
    if sys.platform != "win32":
        return False

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    _configure_windows_clipboard_api(user32, kernel32)

    data = text.encode("utf-16-le") + b"\x00\x00"

    for _ in range(retries):
        if not user32.OpenClipboard(None):
            time.sleep(delay_secs)
            continue
        try:
            if not user32.EmptyClipboard():
                return False
            _clear_clipboard_snapshot_cache()

            kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
            hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not hglobal:
                return False

            kernel32.GlobalLock.restype = wintypes.LPVOID
            ptr = kernel32.GlobalLock(hglobal)
            if not ptr:
                kernel32.GlobalFree(hglobal)
                return False

            try:
                ctypes.memmove(ptr, data, len(data))
            finally:
                kernel32.GlobalUnlock(hglobal)

            # After SetClipboardData, the system owns the memory handle.
            if not user32.SetClipboardData(CF_UNICODETEXT, hglobal):
                kernel32.GlobalFree(hglobal)
                return False

            return True
        finally:
            user32.CloseClipboard()

    return False


def _windows_clipboard_sequence_number() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        sequence = int(user32.GetClipboardSequenceNumber())
        return sequence if sequence > 0 else None
    except Exception:
        return None


@_serialize_clipboard_access
def _windows_clipboard_snapshot(
    *,
    retries: int = 5,
    delay_secs: float = 0.005,
    cache_on_read: bool = True,
) -> _ClipboardSnapshot | _ClipboardAccessFailed:
    if sys.platform != "win32":
        return _CLIPBOARD_ACCESS_FAILED

    cached = _get_cached_clipboard_snapshot(_windows_clipboard_sequence_number())
    if cached is not None:
        return cached

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    _configure_windows_clipboard_snapshot_api(user32, kernel32)

    for _ in range(retries):
        if not user32.OpenClipboard(None):
            time.sleep(delay_secs)
            continue
        try:
            snapshot = _ClipboardSnapshot(formats=[])
            seen_formats: set[int] = set()
            format_id = 0
            while True:
                # EnumClipboardFormats returns zero for both an empty list
                # and a failed enumeration. Never cache or publish over a
                # partial snapshot (e.g. text copied alongside an image).
                if hasattr(kernel32, "SetLastError"):
                    kernel32.SetLastError(0)
                format_id = int(user32.EnumClipboardFormats(format_id))
                if not format_id:
                    if hasattr(kernel32, "GetLastError") and kernel32.GetLastError():
                        return _refuse_clipboard_snapshot("enumeration_failed")
                    break
                if format_id in seen_formats:
                    return _refuse_clipboard_snapshot("repeated_format")
                if len(seen_formats) >= _MAX_CLIPBOARD_SNAPSHOT_FORMATS:
                    return _refuse_clipboard_snapshot("too_many_formats")
                seen_formats.add(format_id)
                if not _windows_clipboard_format_is_restorable(format_id):
                    snapshot.unsupported_format_count += 1
                    continue

                handle = user32.GetClipboardData(format_id)
                byte_len = int(kernel32.GlobalSize(handle)) if handle else 0
                if byte_len <= 0:
                    # An application format its owner can no longer supply is
                    # empty for every program, so nothing is lost with it. A
                    # Windows text, image or file format still blocks us.
                    if format_id >= _REGISTERED_CLIPBOARD_FORMAT_FIRST:
                        snapshot.unsupported_format_count += 1
                        continue
                    return _refuse_clipboard_snapshot("unreadable_format")
                if snapshot.total_bytes + byte_len > _MAX_CLIPBOARD_SNAPSHOT_BYTES:
                    return _refuse_clipboard_snapshot("too_large")

                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return _refuse_clipboard_snapshot("lock_failed")
                try:
                    data = ctypes.string_at(ptr, byte_len)
                finally:
                    kernel32.GlobalUnlock(handle)

                snapshot.formats.append(_ClipboardFormatSnapshot(format_id=format_id, data=data))
                snapshot.total_bytes += byte_len

            # Windows can recreate CF_BITMAP from CF_DIB or CF_DIBV5.
            # A bitmap handle itself is not a movable memory block.
            if 2 in seen_formats and not seen_formats.intersection({8, 17}):
                return _refuse_clipboard_snapshot("bitmap_only")
            if not snapshot.formats and snapshot.unsupported_format_count:
                return _refuse_clipboard_snapshot("unsupported_formats_only")
            snapshot.sequence_number = _windows_clipboard_sequence_number()
            if cache_on_read:
                _store_clipboard_snapshot_cache(snapshot)
            else:
                # The lease caches the original under its restored sequence.
                # Drop a stale copy without starting a timer while the clipboard is locked.
                _clear_clipboard_snapshot_cache()
            return snapshot
        finally:
            user32.CloseClipboard()

    logger.warning("Clipboard snapshot access failed after retries")
    return _CLIPBOARD_ACCESS_FAILED


@_serialize_clipboard_access
def _windows_clipboard_restore_snapshot(
    snapshot: _ClipboardSnapshot,
    *,
    retries: int = 5,
    delay_secs: float = 0.005,
    expected_sequence: int | None = None,
) -> bool:
    if sys.platform != "win32":
        return False

    GMEM_MOVEABLE = 0x0002
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    for _ in range(retries):
        if not user32.OpenClipboard(None):
            time.sleep(delay_secs)
            continue
        try:
            if expected_sequence is not None and _windows_clipboard_sequence_number() != expected_sequence:
                return False
            if not user32.EmptyClipboard():
                return False

            restored_any = False
            for item in snapshot.formats:
                if not _windows_clipboard_format_is_restorable(item.format_id):
                    logger.debug(f"Clipboard restore skipped format {item.format_id}: unsupported handle type")
                    continue
                hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(item.data))
                if not hglobal:
                    logger.debug(f"Clipboard restore skipped format {item.format_id}: GlobalAlloc failed")
                    continue
                ptr = kernel32.GlobalLock(hglobal)
                if not ptr:
                    kernel32.GlobalFree(hglobal)
                    logger.debug(f"Clipboard restore skipped format {item.format_id}: GlobalLock failed")
                    continue
                try:
                    ctypes.memmove(ptr, item.data, len(item.data))
                finally:
                    kernel32.GlobalUnlock(hglobal)

                # After SetClipboardData succeeds, the system owns the handle.
                if not user32.SetClipboardData(item.format_id, hglobal):
                    kernel32.GlobalFree(hglobal)
                    logger.debug(f"Clipboard restore skipped format {item.format_id}: SetClipboardData failed")
                    continue
                restored_any = True
            return restored_any or not snapshot.formats
        finally:
            user32.CloseClipboard()

    return False


def _paste_text(
    text: str,
    *,
    skip_clipboard_restore: bool = False,
    on_marker: Callable[[str], None] | None = None,
    target_guard: InjectionTargetGuard | DictationInsertion | None = None,
    prefer_native_edit: bool = False,
) -> bool:
    # Two streamed finals must never snapshot the preceding temporary
    # transcript as if it were the user's original clipboard.
    with _CLIPBOARD_PASTE_LOCK:
        if _ACTIVE_CLIPBOARD_LEASE is not None and not _ACTIVE_CLIPBOARD_LEASE.wait(2):
            logger.warning("Clipboard paste deferred because the preceding consumer still owns its lease")
            return False
        if isinstance(target_guard, DictationInsertion):
            return _paste_dictation_locked(text, target_guard, on_marker, prefer_native_edit=prefer_native_edit)
        return _paste_text_locked(
            text,
            skip_clipboard_restore=skip_clipboard_restore,
            on_marker=on_marker,
            target_guard=target_guard,
        )


def _paste_dictation_locked(
    text: str,
    guard: DictationInsertion,
    on_marker: Callable[[str], None] | None,
    *,
    prefer_native_edit: bool,
) -> bool:
    """Release text on an allowed read after dispatch, never on publication."""
    global _ACTIVE_CLIPBOARD_LEASE
    if sys.platform != "win32" or not guard.allows() or guard.target is None:
        return False
    text = single_line_for_console(text, guard)
    edit = standard_edit_paste_target(guard) if prefer_native_edit and Config.FAST_CLIPBOARD_PASTE else None
    if edit is None:
        _wait_for_hotkey_release()
    if not guard.allows():
        return False
    if on_marker:
        on_marker("injection_target_validated")
    # A copy made between saving and taking over the clipboard is safe to save
    # again. After publication, a newer copy always ends this insertion.
    for remaining in (2, 1, 0):
        lease, published = _publish_dictation_lease(text, guard)
        if lease.status != "clipboardChangedBeforePublish" or not remaining:
            break
    return _dispatch_dictation_lease(lease, guard, on_marker, edit, published=published)


def _publish_dictation_lease(text: str, guard: DictationInsertion) -> tuple[WindowsClipboardLease, bool]:
    global _ACTIVE_CLIPBOARD_LEASE
    assert guard.target is not None
    snapshot = _windows_clipboard_snapshot(cache_on_read=False, retries=CLIPBOARD_OPEN_ATTEMPTS)
    if not isinstance(snapshot, _ClipboardSnapshot) or not snapshot.sequence_number:
        raise _ClipboardUnusable("clipboard_not_saved")
    lease = WindowsClipboardLease(
        text,
        [(item.format_id, item.data) for item in snapshot.formats],
        target_process_id=guard.target.process_id,
        restore_delay_ms=Config.PASTE_RESTORE_DELAY_MS,
        expected_sequence=snapshot.sequence_number,
        dictation=guard,
        fast_paste=Config.FAST_CLIPBOARD_PASTE,
        early_restore=Config.PASTE_ACKNOWLEDGED_RESTORE,
        on_restored=lambda restored_seq, snap=snapshot: _store_clipboard_snapshot_cache(
            snap, sequence_number=restored_seq, unsupported_format_count=0
        ),
    )
    # Always hand the lease to its owner thread. It checks the guard again before
    # touching the clipboard, and only it can mark the lease as finished. A lease
    # registered here but never published would block every later paste.
    _ACTIVE_CLIPBOARD_LEASE = lease
    published = lease.publish()
    if not published and lease.status in {"clipboardOpenFailed", "clipboardEmptyFailed"} and guard.allows():
        raise _ClipboardUnusable("clipboard_busy")
    return lease, published


def _dispatch_dictation_lease(
    lease: WindowsClipboardLease,
    guard: DictationInsertion,
    on_marker: Callable[[str], None] | None,
    edit: int | None,
    *,
    published: bool,
) -> bool:
    def declined_before_dispatch() -> bool:
        # The owner thread may already have exited and cleared its guard.
        if lease.status in {"clipboardChangedBeforePublish", "clipboardChanged"}:
            guard.skip("clipboard_changed", "newer_copy")
        return False

    if not published:
        return declined_before_dispatch()
    dispatched = False

    def before_dispatch() -> bool:
        nonlocal dispatched
        if not guard.allows() or not lease.arm_dictation_paste():
            return declined_before_dispatch()
        dispatched = True
        return True

    try:
        if on_marker:
            on_marker("clipboard_set")
        if not guard.allows():
            return False
        if on_marker:
            on_marker("paste_requested")
        if edit is None:
            _send_paste_shortcut(before_dispatch=before_dispatch)
        elif before_dispatch():
            send_edit_paste(edit)
        if not dispatched:
            return False
        if on_marker:
            on_marker("paste")
    except Exception:
        # An uncertain dispatch is terminal. Do not retry even on a later final.
        guard.skip("insertion_unconfirmed", "dispatch_uncertain")
        return False
    finally:
        lease.finish(dispatched=dispatched)
    if not lease.wait_for_handoff():
        guard.allows()  # distinguish a lost foreground from a missing receipt
        return False
    return True


def _paste_text_locked(
    text: str,
    *,
    skip_clipboard_restore: bool = False,
    on_marker: Callable[[str], None] | None = None,
    target_guard: InjectionTargetGuard | None = None,
) -> bool:
    """
    Inject text via clipboard paste (Ctrl+V).

    OPTIMIZATIONS:
    - App-specific pre-delay: 0ms for most apps, configured delay only for Word/Outlook
    - Optional skip_clipboard_restore for maximum speed (saves ~25ms + background thread)
    - Faster clipboard retry loops (25ms worst case vs 200ms before)
    """
    if not HAS_GUI:
        return False
    if not Config.PASTE_ACKNOWLEDGED_RESTORE and not _ensure_gui_modules():
        return False
    if sys.platform != "win32":
        return False

    target = target_guard or _coerce_injection_target_guard(_expected_injection_target_title())
    if not _foreground_target_guard_allows_dispatch(
        target,
        phase="before_clipboard_set",
    ):
        return False
    if on_marker:
        on_marker("injection_target_validated")

    # Only save previous clipboard if we're going to restore it. This uses a
    # full format snapshot so image/file/HTML clipboard assets are not replaced
    # permanently by the transcript text.
    previous_clipboard = None if skip_clipboard_restore else _windows_clipboard_snapshot()

    if previous_clipboard is _CLIPBOARD_ACCESS_FAILED:
        logger.warning("Current clipboard could not be snapshotted; skipping paste to avoid overwriting it")
        return False

    global _ACTIVE_CLIPBOARD_LEASE
    lease = None
    if isinstance(previous_clipboard, _ClipboardSnapshot) and Config.PASTE_ACKNOWLEDGED_RESTORE:
        foreground = _active_foreground_target_snapshot()
        if foreground is not None and foreground.process_id:
            lease = WindowsClipboardLease(
                text,
                [(item.format_id, item.data) for item in previous_clipboard.formats],
                target_process_id=foreground.process_id,
                restore_delay_ms=Config.PASTE_RESTORE_DELAY_MS,
                expected_sequence=previous_clipboard.sequence_number,
                on_restored=lambda restored_seq, snap=previous_clipboard: _store_clipboard_snapshot_cache(
                    snap, sequence_number=restored_seq, unsupported_format_count=0
                ),
            )
            if not lease.publish():
                # Publication failed before input dispatch. The lease owns
                # any recovery; no retry may race its owner thread.
                _ACTIVE_CLIPBOARD_LEASE = lease
                return False
            _ACTIVE_CLIPBOARD_LEASE = lease

    if lease is None and not _windows_clipboard_set_text(text):
        if isinstance(previous_clipboard, _ClipboardSnapshot):
            _windows_clipboard_restore_snapshot(previous_clipboard)
        return False
    clipboard_sequence_after_set = _windows_clipboard_sequence_number()
    if on_marker:
        on_marker("clipboard_set")

    paste_dispatched = False
    try:
        # OPTIMIZED: App-specific pre-delay (0ms for most apps, ~80ms only for Word/Outlook)
        # The delayed-render owner supplies text synchronously on request; it
        # needs no arbitrary clipboard settling delay, including in Office.
        pre_delay_ms = 0 if lease is not None else _get_pre_delay_for_window()
        if pre_delay_ms:
            time.sleep(pre_delay_ms / 1000.0)

        if not _foreground_target_guard_allows_dispatch(
            target,
            phase="before_paste_dispatch",
        ):
            return False

        # Select exactly one input backend before dispatch. Once an input API
        # has been called, an exception cannot prove that Ctrl+V was not
        # partially delivered. Retrying through another backend could paste
        # twice or into a newly focused window, so an uncertain dispatch is
        # terminal and deliberately suppresses every outer auto fallback.
        def dispatch_keyboard() -> None:
            keyboard.press_and_release("ctrl+v")

        def dispatch_pyautogui() -> None:
            pyautogui.hotkey("ctrl", "v", interval=0.05)

        dispatch: Callable[[], None] | None = None
        if lease is not None:
            dispatch = _send_paste_shortcut
        elif _ensure_gui_modules() and keyboard and hasattr(keyboard, "press_and_release"):
            dispatch = dispatch_keyboard
        elif pyautogui and hasattr(pyautogui, "hotkey"):
            dispatch = dispatch_pyautogui
        if dispatch is None:
            return False

        paste_dispatched = True
        if lease is not None:
            lease.arm_for_paste()
        if on_marker:
            on_marker("paste_requested")
        try:
            dispatch()
        except Exception as exc:
            logger.warning(
                f"Clipboard paste dispatch returned an uncertain result; unsafe retries disabled ({type(exc).__name__})"
            )
            if on_marker:
                on_marker("paste_dispatch_uncertain")
            return True
        if on_marker:
            on_marker("paste")

        if not _foreground_target_guard_allows_dispatch(
            target,
            phase="after_paste_dispatch",
            identity_only=True,
        ):
            # Ctrl+V has already been dispatched. Never report this as an
            # unattempted paste because `auto` would then send the same text a
            # second time through SendInput/typing. External benchmark evidence
            # still fails closed on this diagnostic marker.
            if on_marker:
                on_marker("target_changed_after_paste")
            return True

        if Config.DEBUG:
            logger.info(
                f"Injected via clipboard paste (pre_delay={pre_delay_ms}ms, restore={not skip_clipboard_restore})"
            )
        return True
    finally:
        if lease is not None:
            lease.finish(dispatched=paste_dispatched)
            # When Ctrl+V has already been dispatched, let the background lease
            # thread handle restoration asynchronously instead of blocking the
            # hot path for 60 ms on every non-Edit window. Wait briefly only
            # when aborting before dispatch so the snapshot is restored promptly.
            if not paste_dispatched:
                lease.wait(0.06)
        elif skip_clipboard_restore or not isinstance(previous_clipboard, _ClipboardSnapshot):
            pass  # Skip restoration for speed or no previous content
        else:
            restore_delay_ms = max(0, int(getattr(Config, "PASTE_RESTORE_DELAY_MS", 0) or 0)) if paste_dispatched else 0

            def _restore_if_unchanged():
                try:
                    current_sequence = _windows_clipboard_sequence_number()
                    if (
                        clipboard_sequence_after_set is None
                        or current_sequence is None
                        or current_sequence != clipboard_sequence_after_set
                    ):
                        return
                    _windows_clipboard_restore_snapshot(
                        previous_clipboard, expected_sequence=clipboard_sequence_after_set
                    )
                except Exception:
                    pass

            if restore_delay_ms <= 0:
                _restore_if_unchanged()
            else:
                t = threading.Timer(restore_delay_ms / 1000.0, _restore_if_unchanged)
                t.daemon = True
                t.start()


def _tauri_inject_text(
    text: str,
    *,
    on_marker: Callable[..., None] | None = None,
) -> bool:
    client_timeout_seconds = 2.5
    deadline_ms = 2000
    expected_target_title = _expected_injection_target_title()

    payload = {
        "text": text,
        "restoreClipboard": True,
        "restoreDelayMs": max(0, int(getattr(Config, "PASTE_RESTORE_DELAY_MS", 1500) or 0)),
        "preDelayMode": "auto",
        "preDelayMs": Config.PASTE_PRE_DELAY_MS,
        "dispatch": "ctrlV",
        "maxClipboardRetries": 5,
        "clipboardRetryDelayMs": 5,
        "deadlineMs": deadline_ms,
    }
    if expected_target_title:
        payload["expectedForegroundTitle"] = expected_target_title
    try:
        call_started_ns = time.perf_counter_ns()
        response = call_shell_ipc("injectText", payload, timeout_seconds=client_timeout_seconds)
        call_finished_ns = time.perf_counter_ns()
    except Exception as exc:
        logger.warning(f"Tauri text injection failed: {type(exc).__name__}")
        record_command_diagnostic(
            "injectText",
            False,
            error_code="transportException",
            fallback_reason=f"{type(exc).__name__}: {exc}",
        )
        return False
    if not response.get("success"):
        error_code = response.get("errorCode") or "unknown"
        fallback_reason = response.get("fallbackReason") or ""
        logger.warning(f"Tauri text injection failed: {error_code} {fallback_reason}".strip())
        record_command_diagnostic(
            "injectText",
            False,
            error_code=str(error_code),
            fallback_reason=str(fallback_reason),
            response=response,
        )
        return False

    response_payload = response.get("payload")
    if not isinstance(response_payload, dict) or response_payload.get("method") != "tauri":
        logger.warning("Tauri text injection failed: invalid shell IPC payload")
        record_command_diagnostic(
            "injectText",
            False,
            error_code="invalidPayload",
            fallback_reason="invalid shell IPC payload",
            response=response,
        )
        return False
    markers = response_payload.get("markers") if isinstance(response_payload, dict) else None
    required_markers = {"clipboard_set", "paste"}
    marker_set = {marker for marker in markers if isinstance(marker, str)} if isinstance(markers, list) else set()
    missing_markers = sorted(required_markers - marker_set)
    if missing_markers:
        missing_label = ", ".join(missing_markers)
        logger.warning(f"Tauri text injection failed: missing marker(s): {missing_label}")
        record_command_diagnostic(
            "injectText",
            False,
            error_code=("missingPasteMarker" if missing_markers == ["paste"] else "missingInjectionMarker"),
            fallback_reason=f"missing marker(s): {missing_label}",
            response=response,
        )
        return False
    if on_marker:
        for marker in markers:
            if marker in {"clipboard_set", "paste"}:
                timestamp_ns = _tauri_marker_timestamp_ns(
                    response_payload,
                    marker,
                    call_started_ns=call_started_ns,
                    call_finished_ns=call_finished_ns,
                )
                canonical_alias = "injection_target_validated" if marker == "clipboard_set" else "paste_requested"
                if timestamp_ns is None:
                    on_marker(canonical_alias)
                    on_marker(marker)
                else:
                    on_marker(canonical_alias, timestamp_ns)
                    on_marker(marker, timestamp_ns)
    record_command_diagnostic("injectText", True, response=response)
    return True


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _tauri_marker_timestamp_ns(
    response_payload: dict,
    marker: str,
    *,
    call_started_ns: int,
    call_finished_ns: int,
) -> int | None:
    timings = response_payload.get("timingsMs")
    if not isinstance(timings, dict):
        return None
    timing_key = {"clipboard_set": "clipboardSet", "paste": "pasteDispatch"}.get(marker)
    if not timing_key:
        return None
    total_ms = _finite_number(timings.get("total"))
    marker_ms = _finite_number(timings.get(timing_key))
    if total_ms is None or marker_ms is None:
        return None
    remaining_ms = max(0.0, total_ms - marker_ms)
    estimated_ns = int(call_finished_ns - (remaining_ms * 1_000_000))
    return max(call_started_ns, min(call_finished_ns, estimated_ns))


def _text_injection_executor() -> ThreadPoolExecutor:
    """Return the one ordered worker for clipboard, Office COM, and input dispatch.

    Insertion can wait for a preceding clipboard lease (up to two seconds), an
    application pre-delay, a bounded Office COM call, or per-character typing.
    On the asyncio loop those waits stalled WebSocket delivery, health checks,
    and a successor recording's pipeline. A single worker keeps insertions in
    submission order across pipelines and deferred session output.
    """
    global _TEXT_INJECTION_EXECUTOR
    with _TEXT_INJECTION_EXECUTOR_LOCK:
        if _TEXT_INJECTION_EXECUTOR is None:
            _TEXT_INJECTION_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scriber-text-injection")
        return _TEXT_INJECTION_EXECUTOR


async def _run_text_injection(function: Callable[..., bool], /, *args: Any, **kwargs: Any) -> bool:
    """Insert on the injection worker, honoring cancellation only before dispatch.

    Cancellation withdraws an insertion still queued behind another one: by the
    time the worker frees up, focus may belong to an unrelated application. A
    started paste cannot be withdrawn, so the caller observes its outcome and
    callbacks before unwinding, exactly as the former synchronous call did.
    """
    queued = _text_injection_executor().submit(functools.partial(function, *args, **kwargs))
    worker = asyncio.wrap_future(queued)
    try:
        await asyncio.wait((worker,))
    except asyncio.CancelledError:
        if not queued.cancel():
            await await_with_delayed_cancellation(worker)
        raise
    return bool(worker.result())


class TextInjector(FrameProcessor):
    def __init__(
        self,
        inject_immediately: bool = False,
        enabled: bool = True,
        on_injected: Callable[[str], None] | None = None,
        on_injection_marker: Callable[..., None] | None = None,
        target_guard: InjectionTargetGuard | DictationInsertion | None = None,
        injection_method: str | None = None,
    ):
        super().__init__()
        # A Live Mic destination belongs to the stop gesture. Keep finalized
        # segments together while the user is still choosing the text field.
        self.inject_immediately = inject_immediately
        self._holding_for_stop = inject_immediately and isinstance(target_guard, DictationInsertion)
        self.enabled = bool(enabled)
        self.on_injected = on_injected
        self.on_injection_marker = on_injection_marker
        self.target_guard = target_guard
        self.injection_method = str(injection_method or "").strip().lower() or None
        self._buffer = []
        self._last_injected = ""
        # Immediate finals are owned here, not by Pipecat's process task: the
        # Soniox manual stop ends the pipeline with CancelFrame, which cancels
        # an in-flight process_frame and would withdraw a queued insertion.
        self._pending_immediate: list[str] = []
        self._immediate_drain: asyncio.Task[None] | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, InterimTranscriptionFrame):
            # Skip interim injections to avoid cursor jitter.
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, TranscriptionFrame):
            if frame.text and frame.text != self._last_injected:
                if not self.enabled:
                    pass
                elif self.inject_immediately and not self._holding_for_stop:
                    self._queue_immediate(frame.text.strip() + " ")
                else:
                    # Buffer finalized transcript segments; inject as one block at end of utterance.
                    self._buffer.append(frame.text.strip())
                self._last_injected = frame.text
        elif isinstance(frame, StartFrame):
            self._buffer = []
            self._last_injected = ""
            self._prepare_dictation()
        elif isinstance(frame, (EndFrame, StopFrame, CancelFrame)):
            await self.flush_async()

        await self.push_frame(frame, direction)

    def _prepare_dictation(self) -> None:
        # Deferred and polished sessions also use this ordered worker. Resolve
        # the editor and its selection afresh only when the text is ready.
        guard = self.target_guard
        if (
            sys.platform == "win32"
            and HAS_GUI
            and isinstance(guard, DictationInsertion)
            and guard.target is not None
            and not Config.DISABLE_TEXT_INJECTION
            and (self.injection_method or Config.INJECT_METHOD) == "auto"
        ):
            with suppress(RuntimeError):  # The worker may already be shutting down.
                _text_injection_executor().submit(prepare_office_insert, guard.target.window_handle)

    def _take_flush_text(self) -> str:
        """Return the buffered utterance exactly as it will be inserted, then clear it."""
        buffered, self._buffer = self._buffer, []
        if not self.enabled:
            return ""
        if not buffered:
            logger.debug("TextInjector flush: buffer is empty")
            return ""
        text = " ".join(buffered).strip()
        if not text:
            logger.debug("TextInjector flush: buffer joined to empty string")
            return ""
        logger.debug(f"TextInjector flush: injecting {len(text)} chars")
        return text + " "

    def flush(self):
        text = self._take_flush_text()
        if text:
            self._inject_text_safely(text)

    def release_realtime_finals(self) -> None:
        """Send ready words at stop, then let late finals follow on the same worker."""
        if not self._holding_for_stop:
            return
        self._holding_for_stop = False
        if text := self._take_flush_text():
            self._queue_immediate(text)

    async def flush_async(self) -> None:
        self.release_realtime_finals()
        await self._wait_for_immediate_insertions()
        text = self._take_flush_text()
        if text:
            await self._inject_text_async(text)

    def _queue_immediate(self, text: str) -> None:
        self._pending_immediate.append(text)
        drain = self._immediate_drain
        if drain is None or drain.done():
            self._immediate_drain = asyncio.get_running_loop().create_task(
                self._drain_immediate(),
                name="scriber-immediate-text-injection",
            )

    async def _drain_immediate(self) -> None:
        # Each clipboard paste can wait for the previous paste's lease (up to
        # its restore delay). Finals arriving meanwhile are inserted together
        # instead of queueing one lease wait each.
        while self._pending_immediate:
            text = "".join(self._pending_immediate)
            self._pending_immediate.clear()
            await self._inject_text_async(text)

    async def _wait_for_immediate_insertions(self) -> None:
        drain = self._immediate_drain
        if drain is not None and not drain.done():
            # A cancelled waiter must not cancel speech that already arrived.
            await asyncio.shield(drain)

    async def cleanup(self):
        try:
            await self._wait_for_immediate_insertions()
        finally:
            await super().cleanup()

    async def _inject_text_async(self, text: str) -> bool:
        return await _run_text_injection(self._inject_text_safely, text)

    def _inject_text_safely(self, text: str) -> bool:
        try:
            self._inject_text(text)
            if isinstance(self.target_guard, DictationInsertion):
                return self.target_guard.delivered and self.target_guard.reason is None
            return True
        except Exception as exc:
            if isinstance(self.target_guard, DictationInsertion):
                self.target_guard.skip("insertion_unconfirmed")
            # Exception text can echo inserted characters; log the type only.
            logger.warning("Text injection failed; transcript retained ({})", type(exc).__name__)
            return False

    def _inject_dictation(self, text: str, method: str, guard: DictationInsertion) -> None:
        if not guard.delivered:
            guard.settle()
        if not guard.allows():
            return
        if method not in {"auto", "paste"}:
            # Global keystrokes and legacy shell IPC cannot bind delivery to
            # this HWND. An explicit selection must never silently use paste.
            guard.skip("method_unsupported")
            return
        if not HAS_GUI:
            guard.skip("target_unavailable")
            return
        if method == "auto":
            result = try_insert_office_text(text, validate_target=guard.allows, on_marker=self._notify_injection_marker)
            # Older clients supply just the root window. They cannot opt into
            # anonymous reads, so retain their direct Chromium delivery path.
            fast_paste = Config.FAST_CLIPBOARD_PASTE and guard.target is not None and guard.target.focus_handle
            if result is DirectInsertOutcome.UNAVAILABLE and not fast_paste:
                result = try_insert_chromium_text(text, guard, on_marker=self._notify_injection_marker)
            if result is DirectInsertOutcome.INSERTED:
                guard.delivered = True
                self._notify_injected(text)
                return
            if result is not DirectInsertOutcome.UNAVAILABLE:
                guard.skip("insertion_unconfirmed", "direct_write_uncertain")
                return
        try:
            pasted = _paste_text(
                text, on_marker=self._notify_injection_marker, target_guard=guard, prefer_native_edit=method == "auto"
            )
        except _ClipboardUnusable as exc:
            # No paste was sent, so a verified browser editor can still take
            # the text directly. An explicit paste choice is never replaced.
            pasted = (
                method == "auto"
                and try_insert_chromium_text(text, guard, on_marker=self._notify_injection_marker)
                is DirectInsertOutcome.INSERTED
            )
            if not pasted:
                guard.skip("insertion_unconfirmed", str(exc))
        if not pasted:
            guard.skip("insertion_unconfirmed", "no_reader")
            return
        guard.delivered = True
        self._notify_injected(text)

    def _inject_text(self, text: str):
        """Insert into the current target with no retry after an uncertain write.

        Auto first uses the focused classic Office editor's native object
        model, then clipboard paste, Unicode SendInput, and legacy typing.
        Explicit modes and process-bound benchmark targets retain their strict
        routes. Dispatch completion alone is not proof of visible target text.
        """
        if getattr(Config, "DISABLE_TEXT_INJECTION", False):
            logger.info("Text injection disabled via SCRIBER_DISABLE_TEXT_INJECTION")
            return

        try:
            method = self.injection_method or (getattr(Config, "INJECT_METHOD", "auto") or "auto").lower().strip()
        except Exception:
            method = "auto"
        if method not in {"auto", "type", "paste", "sendinput", "tauri"}:
            method = "auto"

        if isinstance(self.target_guard, DictationInsertion):
            self._inject_dictation(text, method, self.target_guard)
            return

        target_guard = self.target_guard or _coerce_injection_target_guard(_expected_injection_target_title())
        if not _foreground_target_guard_allows_dispatch(
            target_guard,
            phase="before_injection",
        ):
            return

        strict_target_guard = bool(
            self.target_guard is not None
            and self.target_guard.process_id is not None
            and self.target_guard.process_creation_time_100ns is not None
        )
        if strict_target_guard and method not in {"auto", "paste"}:
            logger.warning("Strict target-bound text injection supports guarded clipboard paste only")
            return

        if method == "tauri":
            if target_guard and (
                target_guard.process_id is not None or target_guard.process_creation_time_100ns is not None
            ):
                logger.warning(
                    "Tauri text injection skipped because the native IPC path "
                    "cannot enforce the requested target process generation"
                )
                return
            if _tauri_inject_text(text, on_marker=self._notify_injection_marker):
                self._notify_injected(text)
            return

        if not HAS_GUI:
            logger.info(f"[MOCK INJECT] {len(text)} chars")
            return

        paste_kwargs = {"skip_clipboard_restore": False}
        if self.on_injection_marker:
            paste_kwargs["on_marker"] = self._notify_injection_marker
        # Config-derived title guards remain resolved inside `_paste_text` for
        # backwards compatibility. Only the immutable per-instance contract
        # must be threaded explicitly through every dispatch phase.
        if self.target_guard is not None:
            paste_kwargs["target_guard"] = self.target_guard

        # Explicit modes are strict. Only "auto" falls back across methods.
        if method == "paste":
            if not _paste_text(text, **paste_kwargs):
                logger.warning("Clipboard paste injection failed")
            else:
                self._notify_injected(text)
            return

        if method == "sendinput":
            if not _foreground_target_guard_allows_dispatch(
                target_guard,
                phase="before_sendinput_dispatch",
            ):
                return
            if _send_input_text(text):
                if Config.DEBUG:
                    logger.info(f"Injected via SendInput ({len(text)} chars, instant)")
                self._notify_injected(text)
            else:
                logger.warning("SendInput injection failed")
            return

        if method == "auto":
            if not strict_target_guard:
                office_result = try_insert_office_text(
                    text,
                    validate_target=lambda: _foreground_target_guard_allows_dispatch(
                        target_guard,
                        phase="before_office_dispatch",
                    ),
                    on_marker=self._notify_injection_marker,
                )
                if office_result is DirectInsertOutcome.INSERTED:
                    self._notify_injected(text)
                    return
                if office_result in {DirectInsertOutcome.UNCERTAIN, DirectInsertOutcome.CANCELLED}:
                    logger.warning("Office insertion interrupted; transcript retained and unsafe retries disabled")
                    return
            if _paste_text(text, **paste_kwargs):
                self._notify_injected(text)
                return
            if strict_target_guard:
                logger.warning("Guarded clipboard paste failed before dispatch; unsafe fallbacks disabled")
                return
            logger.debug("Clipboard paste failed; trying SendInput")
            if not _foreground_target_guard_allows_dispatch(
                target_guard,
                phase="before_sendinput_fallback",
            ):
                return
            if _send_input_text(text):
                if Config.DEBUG:
                    logger.info(f"Injected via SendInput ({len(text)} chars, instant)")
                self._notify_injected(text)
                return
            logger.debug("SendInput also failed; falling back to keystroke typing")

        # Last resort: character-by-character typing (slow but most compatible)
        if not _foreground_target_guard_allows_dispatch(
            target_guard,
            phase="before_keyboard_dispatch",
        ):
            return
        if _ensure_gui_modules() and keyboard is not None:
            try:
                keyboard.write(text, delay=0.01)  # 10ms per char
            except Exception as exc:
                # Earlier characters may already be in the target; typing the
                # whole text again through pyautogui would duplicate them.
                logger.warning(
                    "Keystroke typing interrupted ({}); transcript retained and unsafe retries disabled",
                    type(exc).__name__,
                )
                return
            self._notify_injected(text)
            return
        try:
            if not _ensure_gui_modules() or pyautogui is None:
                raise RuntimeError("pyautogui.write unavailable")
            pyautogui.write(text, interval=0.01)
            self._notify_injected(text)
        except Exception as exc:
            logger.error("Text injection failed with all methods ({})", type(exc).__name__)

    def _notify_injected(self, text: str) -> None:
        if not self.on_injected:
            return
        try:
            self.on_injected(text)
        except Exception as exc:
            logger.debug(f"TextInjector on_injected callback failed: {exc}")

    def _notify_injection_marker(self, marker: str, timestamp_ns: int | None = None) -> None:
        if not self.on_injection_marker:
            return
        try:
            if timestamp_ns is None:
                self.on_injection_marker(marker)
            else:
                self.on_injection_marker(marker, timestamp_ns)
        except TypeError as exc:
            if timestamp_ns is None:
                logger.debug(f"TextInjector on_injection_marker callback failed: {exc}")
                return
            try:
                self.on_injection_marker(marker)
            except Exception as fallback_exc:
                logger.debug(f"TextInjector on_injection_marker callback failed: {fallback_exc}")
        except Exception as exc:
            logger.debug(f"TextInjector on_injection_marker callback failed: {exc}")


def inject_text_once(
    text: str,
    *,
    on_injected: Callable[[str], None] | None = None,
    on_injection_marker: Callable[..., None] | None = None,
    target_guard: InjectionTargetGuard | DictationInsertion | None = None,
    injection_method: str | None = None,
) -> bool:
    injector = TextInjector(
        inject_immediately=True,
        enabled=True,
        on_injected=on_injected,
        on_injection_marker=on_injection_marker,
        target_guard=target_guard,
        injection_method=injection_method,
    )
    return injector._inject_text_safely(text)


async def inject_text_once_async(text: str, **kwargs: Any) -> bool:
    """Run :func:`inject_text_once` on the ordered injection worker."""
    return await _run_text_injection(inject_text_once, text, **kwargs)
