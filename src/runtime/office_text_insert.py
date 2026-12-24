"""Clipboard-free insertion into the exact focused classic Office editor.

The native object model is obtained from the focused _WwG HWND, never from a
global active Word/Outlook instance. Modern Word comments share that HWND
with the document and require a separate check of the focused edit element.
After a write starts, never retry through the clipboard.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from ctypes import wintypes
from dataclasses import dataclass
from functools import cache
from typing import Any, ClassVar

from loguru import logger

from src.core.logging_setup import emit_event
from src.runtime.com_apartment import load_comtypes
from src.runtime.windows_editor import (
    DirectInsertOutcome as OfficeInsertOutcome,
    editor_api as _user32,
    focused_control,
    printable_units,
    send_character,
    window_class,
)

_WORD_COMMAND_UNAVAILABLE = -2146823683  # Word error 4605 (0x800A11FD)


class _OfficeDeadlineExpired(Exception):
    pass


def _cancel_after_deadline(
    stopped: threading.Event,
    expired: threading.Event,
    cancel: Callable[[], None],
    *,
    timeout: float = 0.75,
    interval: float = 0.05,
    last_progress: Callable[[], float] | None = None,
) -> None:
    remaining = timeout
    while remaining > 0:
        if stopped.wait(remaining):
            return
        if last_progress is None:
            break
        remaining = timeout - (time.monotonic() - last_progress())
    expired.set()
    # The deadline can land between calls (E_NOINTERFACE). Keep cancelling
    # until the owner unwinds; later calls must still receive cancellation.
    while not stopped.is_set():
        with suppress(OSError):
            cancel()
        stopped.wait(interval)


@dataclass(frozen=True)
class _EditorIdentity:
    root: int
    focus: int
    process_id: int
    host_class: str


def _focused_editor(api) -> _EditorIdentity | None:
    root = api.GetForegroundWindow()
    if not root:
        return None
    host_class = window_class(api, root).casefold()
    if host_class not in {"opusapp", "rctrl_renwnd32"}:
        return None
    control = focused_control(api, root)
    if not control or window_class(api, control[0]) != "_WwG":
        return None
    focus, pid = control
    return _EditorIdentity(int(root), focus, pid, host_class)


def _unicode_variant(text: str):
    from comtypes.automation import VARIANT, VT_BSTR

    api = ctypes.WinDLL("oleaut32")
    api.SysAllocStringLen.argtypes = [wintypes.LPCWSTR, ctypes.c_uint]
    api.SysAllocStringLen.restype = ctypes.c_void_p
    # comtypes 1.5.0 passes Python len(str) to SysAllocStringLen. Windows
    # expects UTF-16 units, so astral characters would truncate the string.
    value = VARIANT()
    value.vt = VT_BSTR
    value._.c_void_p = api.SysAllocStringLen(text, len(text.encode("utf-16-le")) // 2)
    if not value._.c_void_p:
        raise MemoryError("officeTextAllocationFailed")
    return value


class _WordObject:
    """One Word object, addressed by the fixed member IDs of its interface.

    comtypes would ask Word for the type information of every object first. For
    one insertion, that takes longer than all checks and the insertion together.
    Only the member IDs outlive an insertion, never an object.
    """

    _OBJECTS = frozenset({"Selection", "Document", "Comments", "Application", "Options"})
    _METHODS = frozenset({"TypeText"})
    _member_ids: ClassVar[dict[tuple[str, str], int]] = {}

    def __init__(self, interface: str, pointer: Any) -> None:
        self._interface = interface
        self._pointer = pointer

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        key = self._interface, name
        member = self._member_ids.get(key)
        if member is None:
            member = self._member_ids[key] = self._pointer.GetIDsOfNames(name)[0]
        if name in self._METHODS:
            return lambda *args: self._call(member, 1, *args)
        return self._call(member, 2, returns=name if name in self._OBJECTS else None)

    def _call(self, member: int, kind: int, *args: Any, returns: str | None = None) -> Any:
        from comtypes.automation import DISPPARAMS, VARIANT, VT_DISPATCH, IDispatch, riid_null

        parameters = DISPPARAMS()
        if args:
            # DISPPARAMS releases its values, and so does the caller's VARIANT.
            # Assigning a value copies the text. Copying the structure would not.
            values = (VARIANT * len(args))()
            for position, argument in enumerate(reversed(args)):
                values[position].value = argument
            parameters.cArgs = len(args)
            parameters.rgvarg = values
        result = VARIANT()
        # Without an EXCEPINFO, Word returns its own error code as the HRESULT.
        self._pointer._IDispatch__com_Invoke(
            member, riid_null, 0, kind, parameters, result, None, ctypes.byref(ctypes.c_uint())
        )
        if returns is None:
            return result._get_value()
        # comtypes would generate a Python module for all of Word at this point.
        if result.vt != VT_DISPATCH or not result._.c_void_p:
            raise TypeError("officeObjectUnavailable")
        pointer: Any = ctypes.cast(result._.c_void_p, ctypes.POINTER(IDispatch))
        pointer.AddRef()  # The VARIANT releases its own reference.
        return _WordObject(returns, pointer)


@cache
def _native_bindings():
    """Cache only DLL bindings and Python types, never an editor or COM interface."""
    from comtypes import GUID
    from comtypes.automation import IDispatch

    api = ctypes.OleDLL("oleacc")
    api.AccessibleObjectFromWindow.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.POINTER(IDispatch)),
    ]
    return api, IDispatch


def prepare_office_insert(root: int) -> None:
    """Pay the cold import cost during a recording, without opening a document."""
    try:
        editor = _focused_editor(_user32())
        if editor is not None and editor.root == root:
            _native_bindings()
            if editor.host_class == "opusapp":
                # Word comments need the UI Automation wrapper. Generating it for
                # the first time can use up most of the 750 ms write deadline.
                _automation_interfaces()
    except Exception as exc:
        # Optional preparation must never turn a valid recording into a failure.
        logger.debug("Office insertion preparation unavailable ({})", type(exc).__name__)


def _native_window(editor: _EditorIdentity):
    api, IDispatch = _native_bindings()
    dispatch = ctypes.POINTER(IDispatch)()
    api.AccessibleObjectFromWindow(editor.focus, 0xFFFFFFF0, ctypes.byref(IDispatch._iid_), ctypes.byref(dispatch))
    return _WordObject("Window", dispatch)


@cache
def _automation_interfaces():
    # Only the Windows type library is shared. Acquire fresh apartment-local
    # objects for each insertion, just as for NativeOM.
    from comtypes.client import GetModule

    # Resolve UIAutomationClient 1.0 via its registered library ID. A bare
    # filename would also search the working directory.
    return GetModule(("{944DE083-8FB8-45CF-BCB7-C477ACB2F897}", 1, 0))


def _automation_client():
    from comtypes.client import CreateObject

    uia = _automation_interfaces()
    return CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)


def _focused_comment(editor: _EditorIdentity):
    client = _automation_client()
    uia = _automation_interfaces()
    # GetFocusedElement may return the document even with a comment open.
    # Search only below the exact _WwG owning the accepted stop.
    root = client.ElementFromHandle(editor.focus)
    if root.CurrentProcessId != editor.process_id:
        return None
    focused = client.CreatePropertyCondition(uia.UIA_HasKeyboardFocusPropertyId, True)
    field = root.FindFirst(uia.TreeScope_Descendants, focused)
    if not field:
        # Word can expose the accessibility subtree on the first query.
        # Only repeat the lookup, never a write.
        field = root.FindFirst(uia.TreeScope_Descendants, focused)
    if (
        not field
        or field.CurrentProcessId != editor.process_id
        or field.CurrentControlType != uia.UIA_EditControlTypeId
        or not (field.CurrentAutomationId or "").startswith(("cardEditor_", "postEditor_"))
        or not field.CurrentIsEnabled
    ):
        return None
    value = field.GetCurrentPattern(uia.UIA_ValuePatternId).QueryInterface(uia.IUIAutomationValuePattern)
    if value.CurrentIsReadOnly:
        return None
    return field, value


def _insert_word_comment(
    editor: _EditorIdentity,
    text: str,
    *,
    still_focused: Callable[[], bool],
    on_marker: Callable[[str], None] | None,
    on_progress: Callable[[], None],
) -> OfficeInsertOutcome:
    """Write to a modern Word comment without replacing a pre-existing draft."""
    try:
        comment = _focused_comment(editor)
        if comment is None or not still_focused():
            return OfficeInsertOutcome.CANCELLED
        field, value = comment
        if on_marker:
            on_marker("paste_requested")
        if not field.CurrentHasKeyboardFocus or not still_focused():
            return OfficeInsertOutcome.CANCELLED
        if value.CurrentValue == "":
            uia = _automation_interfaces()
            pattern = field.GetCurrentPattern(uia.UIA_TextPatternId).QueryInterface(uia.IUIAutomationTextPattern)
            if pattern.DocumentRange.GetText(1):
                return OfficeInsertOutcome.CANCELLED
            if (
                value.CurrentIsReadOnly
                or value.CurrentValue != ""
                or not field.CurrentHasKeyboardFocus
                or not still_focused()
            ):
                return OfficeInsertOutcome.CANCELLED
            value.SetValue(text)
            # Word leaves the caret before newly set content. Only move it
            # inside this same, unchanged draft, never after a focus change.
            if value.CurrentValue != text:
                return OfficeInsertOutcome.UNCERTAIN
            end = pattern.DocumentRange
            end.MoveEndpointByRange(uia.TextPatternRangeEndpoint_Start, end, uia.TextPatternRangeEndpoint_End)
            if field.CurrentHasKeyboardFocus and value.CurrentValue == text and still_focused():
                end.Select()
        else:
            # Replacing the complete value would flatten mentions/formatting
            # and ignore the selection. Let Word edit at its actual caret.
            api = _user32()
            units = printable_units(text)
            if not units or value.CurrentIsReadOnly:
                return OfficeInsertOutcome.CANCELLED
            for index, unit in enumerate(units):
                if not field.CurrentHasKeyboardFocus or not still_focused():
                    return OfficeInsertOutcome.UNCERTAIN if index else OfficeInsertOutcome.CANCELLED
                if not send_character(api, editor.focus, unit):
                    return OfficeInsertOutcome.UNCERTAIN
                on_progress()
        if on_marker:
            on_marker("paste")
        return OfficeInsertOutcome.INSERTED
    except Exception:
        # A stale card must never fall through to a paste into the document.
        return OfficeInsertOutcome.UNCERTAIN


def _insert_into_window(
    window,
    text: str,
    *,
    still_focused: Callable[[], bool],
    on_marker,
    expired: Callable[[], bool] = lambda: False,
    editor: _EditorIdentity | None = None,
    on_progress: Callable[[], None] = lambda: None,
) -> OfficeInsertOutcome:
    def read(operation):
        if expired():
            raise _OfficeDeadlineExpired
        return operation()

    selection = read(lambda: window.Selection)
    document = read(lambda: selection.Document)
    if (
        read(lambda: document.ReadOnly)
        or read(lambda: document.ProtectionType) != -1
        or read(lambda: selection.Type) not in {1, 2}
    ):
        return OfficeInsertOutcome.UNAVAILABLE
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r")
    if any(character in normalized for character in ("\0", "\x07")):
        return OfficeInsertOutcome.UNAVAILABLE
    if editor is not None and editor.host_class == "opusapp":
        # Word retains an ordinary main-story Selection (often with zero
        # Comments) while a modern comment owns input. A read-only probe
        # detects the unavailable command BEFORE attempting TypeText.
        try:
            read(lambda: selection.LanguageID)
        except Exception as exc:
            if getattr(exc, "hresult", None) != _WORD_COMMAND_UNAVAILABLE:
                raise
            return _insert_word_comment(
                editor, normalized, still_focused=still_focused, on_marker=on_marker, on_progress=on_progress
            )
    comments = read(lambda: selection.Comments)
    if read(lambda: comments.Count):
        return OfficeInsertOutcome.UNAVAILABLE
    application = read(lambda: selection.Application)
    options = read(lambda: application.Options)
    # comtypes 1.5 returns a truthy VARIANT for VT_ERROR. Require a confirmed Boolean.
    if read(lambda: options.ReplaceSelection) is not True:
        return OfficeInsertOutcome.UNAVAILABLE
    # Cell/row selection contains a structural marker; TypeText has special
    # behavior there. Keep that case on the established clipboard path.
    if "\x07" in (read(lambda: selection.Text) or ""):
        return OfficeInsertOutcome.UNAVAILABLE
    value = _unicode_variant(normalized)
    dispatch = read(lambda: selection.TypeText)
    if not still_focused():
        return OfficeInsertOutcome.CANCELLED
    if on_marker:
        on_marker("paste_requested")
        if not still_focused():
            return OfficeInsertOutcome.CANCELLED
    try:
        dispatch(value)
        if on_marker:
            on_marker("paste")
    except Exception:
        return OfficeInsertOutcome.UNCERTAIN
    return OfficeInsertOutcome.INSERTED


def try_insert_office_text(
    text: str,
    *,
    validate_target: Callable[[], bool],
    on_marker: Callable[[str], None] | None = None,
) -> OfficeInsertOutcome:
    if sys.platform != "win32":
        return OfficeInsertOutcome.UNAVAILABLE
    api = _user32()
    editor = _focused_editor(api)
    if editor is None:
        return OfficeInsertOutcome.UNAVAILABLE
    started = time.perf_counter()
    stopped = threading.Event()
    expired = threading.Event()
    initialized = cancellation_enabled = False
    watchdog = None
    outcome = OfficeInsertOutcome.UNAVAILABLE
    window = None
    try:
        comtypes = load_comtypes()
        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        initialized = True
        ole32 = ctypes.OleDLL("ole32")
        ole32.CoEnableCallCancellation(None)
        cancellation_enabled = True
        thread_id = threading.get_native_id()
        progress = time.monotonic()

        def mark_progress() -> None:
            # Only acknowledged input to a populated comment renews the
            # deadline. A hung COM operation still has the same 750 ms bound.
            nonlocal progress
            progress = time.monotonic()

        def cancel_if_stuck() -> None:
            _cancel_after_deadline(
                stopped, expired, lambda: ole32.CoCancelCall(thread_id, 0), last_progress=lambda: progress
            )

        watchdog = threading.Thread(target=cancel_if_stuck, name="scriber-office-call", daemon=True)
        watchdog.start()
        window = _native_window(editor)
        if expired.is_set():
            raise _OfficeDeadlineExpired
        model_hwnd = int(window.Hwnd)
        model_pid = wintypes.DWORD()
        api.GetWindowThreadProcessId(model_hwnd, ctypes.byref(model_pid))
        if model_pid.value != editor.process_id:
            return OfficeInsertOutcome.UNAVAILABLE
        if api.GetAncestor(model_hwnd, 2) != editor.root:
            # Classic Outlook embeds a Word editor whose Window.Hwnd names a
            # hidden OpusApp host in that same Outlook process. The NativeOM
            # pointer still came directly from the focused message-body HWND.
            model_class = ctypes.create_unicode_buffer(128)
            api.GetClassNameW(model_hwnd, model_class, len(model_class))
            if editor.host_class != "rctrl_renwnd32" or model_class.value != "OpusApp":
                return OfficeInsertOutcome.UNAVAILABLE

        def still_focused() -> bool:
            return not expired.is_set() and _focused_editor(api) == editor and validate_target()

        outcome = _insert_into_window(
            window,
            text,
            still_focused=still_focused,
            on_marker=on_marker,
            expired=expired.is_set,
            editor=editor,
            on_progress=mark_progress,
        )
        # Release apartment-owned COM objects before CoUninitialize.
        window = None
        return outcome
    except Exception as exc:
        outcome = OfficeInsertOutcome.CANCELLED if expired.is_set() else OfficeInsertOutcome.UNAVAILABLE
        # Do not retain apartment-owned objects in an exception traceback past
        # CoUninitialize, including a failed preflight property access.
        exc.__traceback__ = None
        return outcome
    finally:
        window = None
        stopped.set()
        if watchdog is not None:
            watchdog.join()
        if cancellation_enabled:
            with suppress(OSError):
                ole32.CoDisableCallCancellation(None)
        if initialized:
            comtypes.CoUninitialize()
        emit_event(
            logger,
            "Office text insertion finished",
            level="DEBUG",
            event="injector.office.complete",
            workflow="live_mic",
            stage="text_injection",
            duration_ms=round((time.perf_counter() - started) * 1000, 3),
            outcome="succeeded"
            if outcome is OfficeInsertOutcome.INSERTED
            else "skipped"
            if outcome in {OfficeInsertOutcome.UNAVAILABLE, OfficeInsertOutcome.CANCELLED}
            else "failed",
            meta={"restore_mode": "clipboardUntouched", "consumer_confirmed": outcome is OfficeInsertOutcome.INSERTED},
        )
