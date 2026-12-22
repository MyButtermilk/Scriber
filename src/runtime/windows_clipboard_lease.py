"""A bounded Windows clipboard lease with a target-consumption receipt.

The message-only owner renders Unicode text on demand. By default, dictation
requires an identified consumer. Fast paste explicitly allows windowless
and background helper reads briefly while the original editor has focus.
Restore checks ownership and sequence under lock. No text or window identity
is logged, and temporary text is excluded from Windows history.
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from ctypes import wintypes
from typing import Any

from loguru import logger

from src.core.logging_setup import emit_event
from src.runtime.dictation_target import DictationInsertion

_WM_RENDERFORMAT = 0x0305
_WM_RENDERALLFORMATS = 0x0306
_WM_DESTROYCLIPBOARD = 0x0307
_WM_SCRIBER_WAKE = 0x8000
_INFINITE = 0xFFFFFFFF
_CF_UNICODETEXT = 13
_SINGLE_READ_CONTROL_CLASSES = {"edit"}
_HANDOFF_GRACE_SECONDS = 0.1
# A busy editor may handle Ctrl+V late. Restoring first would paste old content.
_FAST_PASTE_WINDOW_SECONDS = 1.5
# Blink compares the clipboard sequence of the paste event with every later
# read in a page's own handler. An early restore makes that read return an
# empty string, so the editor inserts nothing although we saw a reader.
_PASTE_REREAD_SECONDS = 0.3
_MIN_PASTE_REREAD_SECONDS = 0.04
# Another program may briefly hold the clipboard. Nothing was dispatched yet.
CLIPBOARD_OPEN_ATTEMPTS = 40

_WIN32_LOCK = threading.Lock()
_WIN32_APIS: tuple[Any, Any, type[ctypes.Structure], Any, tuple[int, ...]] | None = None
_HOST_LOCK = threading.Lock()
_CLIPBOARD_LEASE_HOST: _ClipboardLeaseHost | None = None


def _get_win32_clipboard_apis() -> tuple[Any, Any, type[ctypes.Structure], Any, tuple[int, ...]]:
    """Initialize Win32 DLL bindings and exclusion format IDs once per process."""
    global _WIN32_APIS
    if _WIN32_APIS is not None:
        return _WIN32_APIS
    with _WIN32_LOCK:
        if _WIN32_APIS is not None:
            return _WIN32_APIS
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        pointer = ctypes.c_ssize_t
        wndproc_type = ctypes.WINFUNCTYPE(pointer, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, pointer)

        class WNDCLASS(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", wndproc_type),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        signatures = {
            "RegisterClassW": ([ctypes.POINTER(WNDCLASS)], wintypes.ATOM),
            "UnregisterClassW": ([wintypes.LPCWSTR, wintypes.HINSTANCE], wintypes.BOOL),
            "CreateWindowExW": (
                [
                    wintypes.DWORD,
                    wintypes.LPCWSTR,
                    wintypes.LPCWSTR,
                    wintypes.DWORD,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    wintypes.HWND,
                    wintypes.HMENU,
                    wintypes.HINSTANCE,
                    wintypes.LPVOID,
                ],
                wintypes.HWND,
            ),
            "DefWindowProcW": ([wintypes.HWND, wintypes.UINT, ctypes.c_size_t, pointer], pointer),
            "DestroyWindow": ([wintypes.HWND], wintypes.BOOL),
            "OpenClipboard": ([wintypes.HWND], wintypes.BOOL),
            "CloseClipboard": ([], wintypes.BOOL),
            "EmptyClipboard": ([], wintypes.BOOL),
            "GetClipboardOwner": ([], wintypes.HWND),
            "GetOpenClipboardWindow": ([], wintypes.HWND),
            "GetAncestor": ([wintypes.HWND, wintypes.UINT], wintypes.HWND),
            "IsWindowVisible": ([wintypes.HWND], wintypes.BOOL),
            "GetClipboardSequenceNumber": ([], wintypes.DWORD),
            "GetWindowThreadProcessId": ([wintypes.HWND, ctypes.POINTER(wintypes.DWORD)], wintypes.DWORD),
            "GetClassNameW": ([wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            "SetClipboardData": ([wintypes.UINT, wintypes.HANDLE], wintypes.HANDLE),
            "IsClipboardFormatAvailable": ([wintypes.UINT], wintypes.BOOL),
            "RegisterClipboardFormatW": ([wintypes.LPCWSTR], wintypes.UINT),
            "PeekMessageW": (
                [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT],
                wintypes.BOOL,
            ),
            "TranslateMessage": ([ctypes.POINTER(wintypes.MSG)], wintypes.BOOL),
            "DispatchMessageW": ([ctypes.POINTER(wintypes.MSG)], pointer),
            "PostMessageW": ([wintypes.HWND, wintypes.UINT, ctypes.c_size_t, pointer], wintypes.BOOL),
            "MsgWaitForMultipleObjectsEx": (
                [wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD],
                wintypes.DWORD,
            ),
        }
        for name, (args, result) in signatures.items():
            function = getattr(user32, name)
            function.argtypes, function.restype = args, result
        for name, args, result in (
            ("GetModuleHandleW", [wintypes.LPCWSTR], wintypes.HMODULE),
            ("GlobalAlloc", [wintypes.UINT, ctypes.c_size_t], wintypes.HGLOBAL),
            ("GlobalLock", [wintypes.HGLOBAL], wintypes.LPVOID),
            ("GlobalUnlock", [wintypes.HGLOBAL], wintypes.BOOL),
            ("GlobalFree", [wintypes.HGLOBAL], wintypes.HGLOBAL),
        ):
            function = getattr(kernel32, name)
            function.argtypes, function.restype = args, result

        exclusion_formats = tuple(
            fmt
            for fmt in (
                int(user32.RegisterClipboardFormatW("CanIncludeInClipboardHistory")),
                int(user32.RegisterClipboardFormatW("CanUploadToCloudClipboard")),
            )
            if fmt
        )
        _WIN32_APIS = (user32, kernel32, WNDCLASS, wndproc_type, exclusion_formats)
        return _WIN32_APIS


class _ClipboardLeaseHost:
    """Persistent Win32 message-only window and daemon thread for clipboard leases."""

    def __init__(self, apis: tuple[Any, Any, type[ctypes.Structure], Any, tuple[int, ...]]) -> None:
        self._apis = apis
        self._user32 = apis[0]
        self._state_lock = threading.Lock()
        self._pending: deque[WindowsClipboardLease] = deque()
        self._active_lease: WindowsClipboardLease | None = None
        self._hwnd: Any = None
        self._ready = threading.Event()
        self._started = False
        self._closed = False
        self._start_error: str | None = None
        self._thread = threading.Thread(target=self._run, name="scriber-clipboard-lease-host", daemon=True)

    @property
    def user32(self) -> Any:
        return self._user32

    @property
    def start_error(self) -> str | None:
        return self._start_error

    def start(self) -> bool:
        if not self._thread.is_alive() and not self._ready.is_set():
            self._thread.start()
        if not self._ready.wait(2):
            self._closed = True
            self._start_error = "ownerStartTimeout"
            return False
        return self._started and not self._closed and self._thread.is_alive() and bool(self._hwnd)

    def is_alive(self) -> bool:
        return self._started and not self._closed and self._thread.is_alive() and bool(self._hwnd)

    def submit(self, lease: WindowsClipboardLease) -> bool:
        with self._state_lock:
            if not self.is_alive():
                return False
            lease._host = self
            self._pending.append(lease)
        self.wake()
        return True

    def wake(self) -> None:
        hwnd = self._hwnd
        user32 = self._user32
        if hwnd and user32 is not None:
            with suppress(Exception):
                user32.PostMessageW(hwnd, _WM_SCRIBER_WAKE, 0, 0)

    def shutdown(self, timeout: float = 1.0) -> None:
        with self._state_lock:
            self._closed = True
        self.wake()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        user32, kernel32, WNDCLASS, wndproc_type, exclusion_formats = self._apis

        def allocate(data: bytes):
            handle = kernel32.GlobalAlloc(0x0002, max(1, len(data)))
            if not handle:
                raise OSError("clipboardAllocationFailed")
            address = kernel32.GlobalLock(handle)
            if not address:
                kernel32.GlobalFree(handle)
                raise OSError("clipboardAllocationLockFailed")
            ctypes.memmove(address, data, len(data))
            kernel32.GlobalUnlock(handle)
            return handle

        def put(format_id: int, data: bytes) -> None:
            handle = allocate(data)
            if not user32.SetClipboardData(format_id, handle):
                kernel32.GlobalFree(handle)
                raise OSError("clipboardSetFailed")

        @wndproc_type
        def window_proc(hwnd, message, wparam, lparam):
            if message == _WM_SCRIBER_WAKE:
                return 0
            lease = self._active_lease
            try:
                if message == _WM_RENDERFORMAT and wparam == _CF_UNICODETEXT:
                    if lease is None:
                        return 0
                    lease._handle_render_format(user32, kernel32, allocate)
                    return 0
                if message == _WM_RENDERALLFORMATS:
                    if lease is None:
                        return 0
                    lease._handle_render_all_formats(user32, kernel32, allocate, hwnd)
                    return 0
                if message == _WM_DESTROYCLIPBOARD:
                    return 0
            except Exception:
                if lease is not None:
                    lease.status = "clipboardRenderFailed"
                logger.warning("Clipboard delayed rendering failed")
                return 0
            return user32.DefWindowProcW(hwnd, message, wparam, lparam)

        class_name = f"ScriberClipboardLeaseHost_{id(self):x}"
        instance = kernel32.GetModuleHandleW(None)
        registered = False
        try:
            definition = WNDCLASS(lpfnWndProc=window_proc, hInstance=instance, lpszClassName=class_name)
            if not user32.RegisterClassW(ctypes.byref(definition)):
                raise OSError("clipboardOwnerRegistrationFailed")
            registered = True
            hwnd = user32.CreateWindowExW(0, class_name, None, 0, 0, 0, 0, 0, -3, None, instance, None)
            if not hwnd:
                raise OSError("clipboardOwnerCreationFailed")
            self._hwnd = hwnd
            self._started = True
            self._ready.set()

            message = wintypes.MSG()
            while not self._closed:
                while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(message))
                    user32.DispatchMessageW(ctypes.byref(message))

                lease: WindowsClipboardLease | None = None
                with self._state_lock:
                    if self._closed:
                        break
                    if self._pending:
                        lease = self._pending.popleft()
                        self._active_lease = lease

                if lease is None:
                    user32.MsgWaitForMultipleObjectsEx(0, None, _INFINITE, 0x04FF, 4)
                    continue

                try:
                    lease._run_on_host(
                        hwnd=hwnd,
                        user32=user32,
                        kernel32=kernel32,
                        exclusion_formats=exclusion_formats,
                        allocate=allocate,
                        put=put,
                    )
                finally:
                    with self._state_lock:
                        self._active_lease = None
                    lease._host = None
        except Exception as exc:
            self._start_error = str(exc) if isinstance(exc, OSError) else "clipboardOwnerFailed"
            logger.warning("Clipboard lease host exited unexpectedly")
        finally:
            pending_leases: list[WindowsClipboardLease] = []
            with self._state_lock:
                self._closed = True
                self._active_lease = None
                while self._pending:
                    pending_leases.append(self._pending.popleft())
            hwnd = self._hwnd
            self._hwnd = None
            if hwnd:
                with suppress(Exception):
                    user32.DestroyWindow(hwnd)
            if registered:
                with suppress(Exception):
                    user32.UnregisterClassW(class_name, instance)
            for pending in pending_leases:
                pending._host = None
                if pending.status == "starting":
                    pending.status = self._start_error or "clipboardOwnerFailed"
                pending._ready.set()
                pending._handoff.set()
                pending._finished.set()
            self._ready.set()


def _reset_clipboard_lease_host() -> None:
    """Shut down and clear the persistent clipboard lease host (used by tests)."""
    global _CLIPBOARD_LEASE_HOST
    with _HOST_LOCK:
        host = _CLIPBOARD_LEASE_HOST
        _CLIPBOARD_LEASE_HOST = None
    if host is not None:
        host.shutdown()


def _submit_lease_to_host(lease: WindowsClipboardLease) -> bool:
    """Submit a lease to the persistent host, lazily creating or recovering it."""
    global _CLIPBOARD_LEASE_HOST
    apis = _get_win32_clipboard_apis()
    current_user32 = apis[0]
    for _ in range(2):
        stale_host: _ClipboardLeaseHost | None = None
        with _HOST_LOCK:
            host = _CLIPBOARD_LEASE_HOST
            if host is not None and (not host.is_alive() or host.user32 is not current_user32):
                stale_host = host
                _CLIPBOARD_LEASE_HOST = None
                host = None
            if host is None:
                host = _ClipboardLeaseHost(apis)
                _CLIPBOARD_LEASE_HOST = host
        if stale_host is not None:
            stale_host.shutdown()
        if not host.start():
            with _HOST_LOCK:
                if _CLIPBOARD_LEASE_HOST is host:
                    _CLIPBOARD_LEASE_HOST = None
            if host.start_error and lease.status == "starting":
                lease.status = host.start_error
            return False
        if host.submit(lease):
            return True
        with _HOST_LOCK:
            if _CLIPBOARD_LEASE_HOST is host:
                _CLIPBOARD_LEASE_HOST = None
        host.shutdown()
    return False


class WindowsClipboardLease:
    """Own one temporary clipboard publication until consumed or timed out."""

    def __init__(
        self,
        text: str,
        snapshot: Sequence[tuple[int, bytes]],
        *,
        target_process_id: int,
        restore_delay_ms: int,
        expected_sequence: int | None = None,
        dictation: DictationInsertion | None = None,
        fast_paste: bool = False,
        early_restore: bool = True,
        on_restored: Callable[[int], None] | None = None,
    ) -> None:
        self._text_bytes = text.encode("utf-16-le") + b"\0\0"
        self._snapshot = tuple(snapshot)
        self._target_process_id = target_process_id
        self._dictation = dictation
        self._fast_paste = bool(fast_paste and dictation and dictation.target and dictation.target.focus_handle)
        self._reader_kind = "none"
        self._early_restore = early_restore
        self._on_restored = on_restored
        self._handoff = threading.Event()
        self._delivered = False
        self._restore_delay = max(0, restore_delay_ms) / 1000
        if self._fast_paste:
            self._restore_delay = min(self._restore_delay, _FAST_PASTE_WINDOW_SECONDS)
        self._reread_delay = max(_MIN_PASTE_REREAD_SECONDS, min(self._restore_delay, _PASTE_REREAD_SECONDS))
        self._expected_initial_sequence = expected_sequence
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._cancelled = threading.Event()
        self._dispatch_at: float | None = None
        self._restore_at: float | None = None
        self._consumed = False
        self._rendered = False
        self._rendered_at: float | None = None
        self._published = False
        self._mutated = False
        self._sequence = 0
        self._hwnd = None
        self._host: _ClipboardLeaseHost | None = None
        self._created_at = time.perf_counter()
        self.restored_sequence: int | None = None
        self.status = "starting"

    @property
    def mutated(self) -> bool:
        return self._mutated

    def _wake_host(self) -> None:
        host = self._host
        if host is not None:
            host.wake()

    def publish(self) -> bool:
        if sys.platform != "win32":
            return False
        if not _submit_lease_to_host(self):
            self._cancelled.set()
            self._handoff.set()
            self._finished.set()
            self._ready.set()
            if self.status == "starting":
                self.status = "clipboardOwnerCreationFailed"
            return False
        if not self._ready.wait(2):
            self._cancelled.set()
            # A late owner must observe cancellation before publication. If it
            # has already published, keep it responsible for restoring data.
            self.finish(dispatched=False)
            self.status = "ownerStartTimeout"
            return False
        return self._published

    def arm_for_paste(self) -> None:
        self._dispatch_at = time.perf_counter()

    def arm_dictation_paste(self) -> bool:
        """A newer user copy must win both before Ctrl+V and on restore."""
        if not self._hwnd or not self._sequence or self._finished.is_set() or self._cancelled.is_set():
            return False
        user32 = _get_win32_clipboard_apis()[0]
        if user32.GetClipboardOwner() != self._hwnd or user32.GetClipboardSequenceNumber() != self._sequence:
            self.status = "clipboardChanged"
            return False
        self.arm_for_paste()
        return True

    def finish(self, *, dispatched: bool) -> None:
        delay = self._restore_delay if dispatched else 0
        if dispatched and self._dictation is not None and not delay:
            # SendInput can return before the recipient handles Ctrl+V. Use
            # only the existing handoff budget for its first verified read.
            delay = _HANDOFF_GRACE_SECONDS
        self._restore_at = time.perf_counter() + delay
        if self._fast_paste and self._dispatch_at is not None:
            self._restore_at = min(self._restore_at, self._dispatch_at + _FAST_PASTE_WINDOW_SECONDS)
        self._wake_host()

    def _restore_deadline(self) -> float | None:
        deadline = self._restore_at
        if deadline is None or self._rendered_at is None:
            return deadline
        if self._fast_paste:
            # Only the owner thread waits, never the injection worker. A late
            # first reader still gets the whole interval for its next read.
            return self._rendered_at + self._reread_delay
        return deadline if self._restore_delay else self._rendered_at

    def _restore_due(self) -> bool:
        deadline = self._restore_deadline()
        return deadline is not None and time.perf_counter() >= deadline

    def wait(self, timeout: float) -> bool:
        return self._finished.wait(timeout)

    def wait_for_handoff(self) -> bool:
        """Wait for the requested bytes, not for the restore-delay timer."""
        if not self._handoff.wait(min(self._restore_delay + _HANDOFF_GRACE_SECONDS, 2.0)):
            self._cancelled.set()
            self._wake_host()
        return self._delivered

    def _may_render(self, user32, reader, reader_pid: int) -> bool:
        guard = self._dictation
        if guard is None:
            return True
        if self._dispatch_at is None or self._cancelled.is_set() or guard.target is None or self._restore_due():
            return False
        root = user32.GetAncestor(reader, 2) if reader and reader_pid else None  # GA_ROOT
        # Some editors use an invisible clipboard helper in the same process.
        # Never service a second visible top-level window of that application.
        hidden = bool(root and not user32.IsWindowVisible(root))
        intended_reader = bool(
            root and reader_pid == guard.target.process_id and (root == guard.target.window_handle or hidden)
        )
        # A background probe alone cannot revoke a valid paste. But a real
        # focus change observed during any read seals this session immediately.
        if not guard.allows():
            self._cancelled.set()
            self._handoff.set()
            self._wake_host()
            return False
        # Native foreground queries can outlast the caller's handoff wait.
        if self._cancelled.is_set() or self._restore_due() or user32.GetOpenClipboardWindow() != reader:
            return False
        if intended_reader:
            self._reader_kind = "target"
            return True
        # Chromium calls OpenClipboard(NULL). Embedded WebViews may instead
        # use a child of the target or an invisible broker in another process.
        # These reads do not prove identity. Require opt-in and known focus.
        if (
            self._fast_paste
            and (not reader or hidden or root == guard.target.window_handle)
            and time.perf_counter() - self._dispatch_at < _FAST_PASTE_WINDOW_SECONDS
        ):
            self._reader_kind = "helper" if reader else "anonymous"
            return True
        return False

    def _render(self, user32, kernel32, allocate: Callable, reader=None, reader_pid: int = 0) -> bool:
        if self._rendered:
            return False
        handle = allocate(self._text_bytes)
        try:
            # The foreground may have changed since Ctrl+V, or a clipboard
            # monitor may be requesting the delayed format before the app.
            if not self._may_render(user32, reader, reader_pid):
                return False
            if not user32.SetClipboardData(_CF_UNICODETEXT, handle):
                raise OSError("clipboardSetFailed")
            handle = None
            self._rendered = True
            self._rendered_at = time.perf_counter()
            self._sequence = int(user32.GetClipboardSequenceNumber())
            self._delivered = True
            self._handoff.set()
            return True
        finally:
            if handle:
                kernel32.GlobalFree(handle)

    def _handle_render_format(self, user32: Any, kernel32: Any, allocate: Callable) -> None:
        reader = user32.GetOpenClipboardWindow()
        reader_pid = wintypes.DWORD()
        if reader:
            user32.GetWindowThreadProcessId(reader, ctypes.byref(reader_pid))
        reader_class = ctypes.create_unicode_buffer(128)
        if reader:
            user32.GetClassNameW(reader, reader_class, len(reader_class))
        if not self._render(user32, kernel32, allocate, reader, reader_pid.value):
            return
        self._consumed = bool(
            self._early_restore
            and self._dispatch_at is not None
            and reader_pid.value
            and reader_pid.value == self._target_process_id
            and reader_class.value.casefold() in _SINGLE_READ_CONTROL_CLASSES
        )

    def _handle_render_all_formats(self, user32: Any, kernel32: Any, allocate: Callable, hwnd: Any) -> None:
        if self._dictation is not None:
            # Destruction has no authenticated paste reader.
            return
        if user32.OpenClipboard(hwnd):
            try:
                if user32.GetClipboardOwner() == hwnd:
                    self._render(user32, kernel32, allocate)
            finally:
                user32.CloseClipboard()

    def _record_restored_sequence(self, seq_before_close: int, seq_after_close: int) -> None:
        if seq_before_close > 0 and seq_after_close == seq_before_close:
            self.restored_sequence = seq_after_close
            callback = self._on_restored
            if callback is not None:
                with suppress(Exception):
                    callback(seq_after_close)

    def _compute_wait_timeout_ms(self, *, now: float, hard_deadline: float, open_clipboard_busy: bool) -> int | None:
        remaining_secs = hard_deadline - now
        if remaining_secs <= 0:
            return None
        if open_clipboard_busy:
            return min(2, max(1, math.ceil(remaining_secs * 1000)))
        deadline = self._restore_deadline()
        target = min(deadline, hard_deadline) if deadline is not None else hard_deadline
        wait_secs = target - now
        if wait_secs <= 0:
            return 0
        return max(1, math.ceil(wait_secs * 1000))

    def _run_on_host(
        self,
        *,
        hwnd: Any,
        user32: Any,
        kernel32: Any,
        exclusion_formats: tuple[int, ...],
        allocate: Callable,
        put: Callable[[int, bytes], None],
    ) -> None:
        self._hwnd = hwnd
        try:
            if self._cancelled.is_set():
                return
            for _ in range(CLIPBOARD_OPEN_ATTEMPTS):
                if user32.OpenClipboard(self._hwnd):
                    break
                time.sleep(0.005)
            else:
                raise OSError("clipboardOpenFailed")
            try:
                if self._cancelled.is_set():
                    return
                if self._expected_initial_sequence and (
                    int(user32.GetClipboardSequenceNumber()) != self._expected_initial_sequence
                ):
                    raise OSError("clipboardChangedBeforePublish")
                if self._dictation is not None and not self._dictation.allows():
                    return
                if not user32.EmptyClipboard():
                    raise OSError("clipboardEmptyFailed")
                self._mutated = True
                # Windows clipboard history otherwise may consume the delayed
                # format before the intended target has a chance to paste it.
                for format_id in exclusion_formats:
                    put(format_id, b"\0\0\0\0")
                user32.SetClipboardData(_CF_UNICODETEXT, None)
                if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                    raise OSError("clipboardDelayedPublishFailed")
                self._sequence = int(user32.GetClipboardSequenceNumber())
                self._published = True
                self.status = "published"
            finally:
                user32.CloseClipboard()
            # Delayed publication advances the sequence when the clipboard is
            # closed. A pre-close number is stale until the first render.
            self._sequence = int(user32.GetClipboardSequenceNumber())
            self._ready.set()

            message = wintypes.MSG()
            # A missing finish call cannot leave an owner thread alive forever.
            hard_deadline = time.perf_counter() + self._restore_delay + 5
            while True:
                while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(message))
                    user32.DispatchMessageW(ctypes.byref(message))
                if user32.GetClipboardOwner() != self._hwnd:
                    self.status = "clipboardChanged"
                    break
                restore_due = self._restore_due()
                acknowledged = self._consumed and self._restore_at is not None
                want_restore = acknowledged or restore_due or self._cancelled.is_set()
                open_clipboard_busy = False
                if want_restore:
                    if user32.OpenClipboard(self._hwnd):
                        restored = False
                        seq_before_close = 0
                        try:
                            # Both checks run under the same clipboard lock as
                            # EmptyClipboard. A newer user copy always wins.
                            if (
                                user32.GetClipboardOwner() != self._hwnd
                                or not self._sequence
                                or int(user32.GetClipboardSequenceNumber()) != self._sequence
                            ):
                                self.status = "clipboardChanged"
                                break
                            self._restore_snapshot(user32, kernel32, allocate)
                            seq_before_close = int(user32.GetClipboardSequenceNumber())
                            if self._fast_paste and self._delivered:
                                self.status = "fastPaste"
                            else:
                                self.status = "consumerAcknowledged" if self._consumed else "fallbackDelay"
                            restored = True
                        finally:
                            user32.CloseClipboard()
                        if restored:
                            seq_after_close = int(user32.GetClipboardSequenceNumber())
                            self._record_restored_sequence(seq_before_close, seq_after_close)
                        break
                    open_clipboard_busy = True

                timeout_ms = self._compute_wait_timeout_ms(
                    now=time.perf_counter(),
                    hard_deadline=hard_deadline,
                    open_clipboard_busy=open_clipboard_busy,
                )
                if timeout_ms is None:
                    self.status = "clipboardBusyTimeout"
                    # Preserve readable text when a stuck consumer prevents restore.
                    break
                if timeout_ms == 0:
                    continue
                user32.MsgWaitForMultipleObjectsEx(0, None, timeout_ms, 0x04FF, 4)
        except Exception as exc:
            self.status = str(exc) if isinstance(exc, OSError) else "clipboardOwnerFailed"
            if self._mutated and self._hwnd and user32.OpenClipboard(self._hwnd):
                try:
                    if user32.GetClipboardOwner() == self._hwnd:
                        self._restore_snapshot(user32, kernel32, allocate)
                except Exception:
                    logger.warning("Clipboard snapshot recovery failed")
                finally:
                    user32.CloseClipboard()
            emit_event(
                logger,
                "Clipboard lease did not complete",
                level="WARNING",
                event="injector.clipboard.failure",
                workflow="live_mic",
                stage="clipboard_restore",
                outcome="failed",
                error_category=self.status,
            )
        finally:
            self._ready.set()
            self._hwnd = None
            self._snapshot = ()
            self._text_bytes = b""
            self._target_process_id = 0
            self._dictation = None
            self._on_restored = None
            self._handoff.set()
            self._finished.set()
            if self._published:
                emit_event(
                    logger,
                    "Clipboard lease finished",
                    level="DEBUG",
                    event="injector.clipboard.restore",
                    workflow="live_mic",
                    stage="clipboard_restore",
                    duration_ms=round((time.perf_counter() - self._created_at) * 1000, 3),
                    outcome=(
                        "succeeded"
                        if self.status in {"consumerAcknowledged", "fallbackDelay", "fastPaste"}
                        else "skipped"
                        if self.status == "clipboardChanged"
                        else "failed"
                    ),
                    meta={
                        "restore_mode": self.status,
                        "consumer_confirmed": self._consumed,
                        "reader_kind": self._reader_kind,
                        "handoff_delivered": self._delivered,
                    },
                )

    def _restore_snapshot(self, user32, kernel32, allocate: Callable) -> None:
        # Allocate before clearing, so allocation failure retains the current
        # readable clipboard instead of destroying it halfway through restore.
        handles = []
        try:
            for format_id, data in self._snapshot:
                handles.append([format_id, allocate(data)])
            if not user32.EmptyClipboard():
                raise OSError("clipboardRestoreEmptyFailed")
            # The owner HWND now contains the restored snapshot. Destruction
            # must not answer WM_RENDERALLFORMATS with the old temporary text.
            self._rendered = True
            for item in handles:
                if not user32.SetClipboardData(item[0], item[1]):
                    raise OSError("clipboardRestoreSetFailed")
                item[1] = None
        finally:
            for _, handle in handles:
                if handle:
                    kernel32.GlobalFree(handle)
