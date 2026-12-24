import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src import injector
from src.runtime import office_text_insert as office


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows BSTR allocation")
def test_office_unicode_variant_preserves_text_after_surrogate_pair():
    text = "Grüße 👋 und weiter"
    assert office._unicode_variant(text).value == text


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows BSTR allocation")
def test_word_call_hands_over_its_own_copy_of_the_text():
    text = "Grüße 👋 und weiter"
    owned = office._unicode_variant(text)
    seen = []

    class Pointer:
        def _IDispatch__com_Invoke(self, _member, _iid, _lcid, _kind, parameters, *_rest):
            handed_over = parameters.rgvarg[0]
            seen.append((parameters.cArgs, handed_over.value, handed_over._.c_void_p))

    office._WordObject("Selection", Pointer())._call(1, 1, owned)
    # Both sides release their text. The same address would be released twice.
    assert seen[0][:2] == (1, text)
    assert seen[0][2] != owned._.c_void_p
    assert owned.value == text


@pytest.mark.parametrize("focused", [None, 42, 71])
def test_office_preparation_loads_only_bindings_for_the_original_editor(monkeypatch, focused):
    load = Mock()
    editor = SimpleNamespace(root=focused, host_class="rctrl_renwnd32") if focused else None
    monkeypatch.setattr(office, "_user32", Mock())
    monkeypatch.setattr(office, "_focused_editor", Mock(return_value=editor))
    monkeypatch.setattr(office, "_native_bindings", load)
    monkeypatch.setattr(office, "_native_window", lambda *_: pytest.fail("document access during recording"))
    office.prepare_office_insert(42)
    assert load.call_count == int(focused == 42)


@pytest.mark.parametrize(("host_class", "expected"), [("opusapp", 2), ("rctrl_renwnd32", 0)])
def test_word_preparation_loads_the_comment_wrapper_without_a_com_object(monkeypatch, host_class, expected):
    wrapper = Mock(side_effect=[OSError("type library busy"), object()])
    monkeypatch.setattr(office, "_user32", Mock())
    monkeypatch.setattr(office, "_focused_editor", Mock(return_value=SimpleNamespace(root=42, host_class=host_class)))
    monkeypatch.setattr(office, "_native_bindings", Mock())
    monkeypatch.setattr(office, "_automation_interfaces", wrapper)
    monkeypatch.setattr(office, "_automation_client", lambda: pytest.fail("COM object during recording"))
    office.prepare_office_insert(42)
    office.prepare_office_insert(42)  # A failure leaves later loading possible.
    assert wrapper.call_count == expected


def test_failed_preparation_does_not_prevent_later_insertion(monkeypatch):
    load = Mock(side_effect=[ImportError("optional dependency"), object()])
    monkeypatch.setattr(office, "_user32", Mock())
    monkeypatch.setattr(
        office, "_focused_editor", Mock(return_value=SimpleNamespace(root=42, host_class="rctrl_renwnd32"))
    )
    monkeypatch.setattr(office, "_native_bindings", load)
    office.prepare_office_insert(42)
    office.prepare_office_insert(42)
    assert load.call_count == 2


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(office, "_unicode_variant", lambda text: text)
    selection = SimpleNamespace(
        Document=SimpleNamespace(ReadOnly=False, ProtectionType=-1),
        Type=1,
        Comments=SimpleNamespace(Count=0),
        Application=SimpleNamespace(Options=SimpleNamespace(ReplaceSelection=True)),
        Text="selected",
        TypeText=Mock(),
    )
    return SimpleNamespace(Selection=selection)


def test_office_rechecks_focus_before_any_mutation(window):
    result = office._insert_into_window(window, "dictation", still_focused=lambda: False, on_marker=None)
    assert result is office.OfficeInsertOutcome.CANCELLED
    window.Selection.TypeText.assert_not_called()


def test_office_focus_change_inside_marker_stops_before_type_text(window):
    markers = []
    result = office._insert_into_window(window, "speech", still_focused=lambda: not markers, on_marker=markers.append)
    assert markers == ["paste_requested"]
    assert result is office.OfficeInsertOutcome.CANCELLED
    window.Selection.TypeText.assert_not_called()


def test_expiry_between_com_calls_prevents_the_next_read(window):
    expired = False

    class SlowWindow:
        @property
        def Selection(self):
            nonlocal expired
            expired = True
            return window.Selection

    with pytest.raises(office._OfficeDeadlineExpired):
        office._insert_into_window(
            SlowWindow(),
            "dictation",
            still_focused=lambda: True,
            on_marker=None,
            expired=lambda: expired,
        )
    window.Selection.TypeText.assert_not_called()


def test_watchdog_retries_when_deadline_lands_between_com_calls():
    stopped = threading.Event()
    expired = threading.Event()
    attempts = []

    def cancel():
        attempts.append(1)
        if len(attempts) == 3:
            stopped.set()
        else:
            raise OSError("E_NOINTERFACE: no active COM call yet")

    worker = threading.Thread(
        target=lambda: office._cancel_after_deadline(stopped, expired, cancel, timeout=0.01, interval=0.005),
    )
    worker.start()
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert expired.is_set()
    assert len(attempts) == 3


@pytest.mark.parametrize("unsupported", ["read_only", "protected", "comments", "column", "table_cell", "no_replace"])
def test_unsupported_selection_keeps_clipboard_fallback(window, unsupported):
    selection = window.Selection
    if unsupported == "read_only":
        selection.Document.ReadOnly = True
    elif unsupported == "protected":
        selection.Document.ProtectionType = 3
    elif unsupported == "comments":
        selection.Comments.Count = 1
    elif unsupported == "column":
        selection.Type = 4
    elif unsupported == "table_cell":
        selection.Text = "cell\r\x07"
    else:
        selection.Application.Options.ReplaceSelection = False
    result = office._insert_into_window(window, "dictation", still_focused=lambda: True, on_marker=None)
    assert result is office.OfficeInsertOutcome.UNAVAILABLE
    selection.TypeText.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows COM variants")
def test_office_replace_selection_error_keeps_fallback_before_dispatch(window):
    from comtypes.automation import VARIANT

    window.Selection.Application.Options.ReplaceSelection = VARIANT.missing.value
    marker = Mock()
    result = office._insert_into_window(window, "dictation", still_focused=lambda: True, on_marker=marker)
    assert result is office.OfficeInsertOutcome.UNAVAILABLE
    marker.assert_not_called()
    window.Selection.TypeText.assert_not_called()


def test_unicode_and_paragraphs_pass_as_one_operation(window):
    markers = []
    result = office._insert_into_window(
        window, "Grüße 😀.\n\nAbsatz\r\n日本語", still_focused=lambda: True, on_marker=markers.append
    )
    assert result is office.OfficeInsertOutcome.INSERTED
    window.Selection.TypeText.assert_called_once_with("Grüße 😀.\r\rAbsatz\r日本語")
    assert markers == ["paste_requested", "paste"]


def test_failure_after_write_admission_is_terminal(window):
    window.Selection.TypeText.side_effect = OSError("COM disconnected after accepting text")
    result = office._insert_into_window(window, "dictation", still_focused=lambda: True, on_marker=None)
    assert result is office.OfficeInsertOutcome.UNCERTAIN
    window.Selection.TypeText.assert_called_once()


@pytest.fixture
def comment(window, monkeypatch):
    class CommentSelection(SimpleNamespace):
        @property
        def LanguageID(self):
            error = OSError("command unavailable")
            error.hresult = -2146823683
            raise error

    window.Selection = CommentSelection(**vars(window.Selection))
    field, value, pattern = Mock(), Mock(), Mock()
    field.CurrentAutomationId = "cardEditor_test"
    field.CurrentProcessId = 7
    field.CurrentControlType = 50004
    field.CurrentIsEnabled = field.CurrentHasKeyboardFocus = True
    value.CurrentValue = ""
    value.CurrentIsReadOnly = False
    pattern.DocumentRange.GetText.return_value = ""
    field.GetCurrentPattern.return_value.QueryInterface.side_effect = lambda interface: interface
    uia = SimpleNamespace(
        UIA_HasKeyboardFocusPropertyId=30008,
        TreeScope_Descendants=4,
        UIA_EditControlTypeId=50004,
        UIA_ValuePatternId=10002,
        IUIAutomationValuePattern=value,
        UIA_TextPatternId=10014,
        IUIAutomationTextPattern=pattern,
    )
    client = Mock()
    root = client.ElementFromHandle.return_value
    root.CurrentProcessId = 7
    root.FindFirst.return_value = field
    monkeypatch.setattr(office, "_automation_client", lambda: client)
    monkeypatch.setattr(office, "_automation_interfaces", lambda: uia)
    monkeypatch.setattr(office, "_user32", Mock())
    send = Mock(return_value=True)
    monkeypatch.setattr(office, "send_character", send)

    def insert(marker=None):
        result = office._insert_into_window(
            window,
            "ABC",
            editor=office._EditorIdentity(1, 2, 7, "opusapp"),
            still_focused=lambda: True,
            on_marker=marker,
        )
        window.Selection.TypeText.assert_not_called()
        return result

    return SimpleNamespace(field=field, value=value, send=send, insert=insert)


@pytest.mark.parametrize("reason", ["different_edit", "foreign", "read_only", "focus_lost"])
def test_unavailable_word_command_never_authorizes_an_unverified_comment(comment, reason):
    if reason == "different_edit":
        comment.field.CurrentAutomationId = "Body"
    elif reason == "foreign":
        comment.field.CurrentProcessId = 8
    elif reason == "read_only":
        comment.field.CurrentAutomationId = "postEditor_test"
        comment.value.CurrentIsReadOnly = True

    def marker(_name):
        if reason == "focus_lost":
            comment.field.CurrentHasKeyboardFocus = False

    assert comment.insert(marker) is office.OfficeInsertOutcome.CANCELLED
    comment.value.SetValue.assert_not_called()
    comment.send.assert_not_called()


def test_comment_write_with_unknown_result_is_terminal(comment):
    comment.value.SetValue.side_effect = OSError("disconnected")
    assert comment.insert() is office.OfficeInsertOutcome.UNCERTAIN
    comment.value.SetValue.assert_called_once_with("ABC")
    comment.send.assert_not_called()


def test_comment_losing_focus_mid_insert_keeps_existing_draft_and_stops_immediately(comment):
    comment.field.CurrentAutomationId = "postEditor_test"
    comment.value.CurrentValue = "Before and after"

    def send(_api, hwnd, unit):
        assert (hwnd, unit) == (2, ord("A"))
        comment.field.CurrentHasKeyboardFocus = False
        return True

    comment.send.side_effect = send
    assert comment.insert() is office.OfficeInsertOutcome.UNCERTAIN
    comment.send.assert_called_once()
    comment.value.SetValue.assert_not_called()


@pytest.mark.parametrize("result", [office.OfficeInsertOutcome.UNCERTAIN, office.OfficeInsertOutcome.CANCELLED])
def test_auto_never_retries_an_uncertain_or_cancelled_office_write(monkeypatch, result):
    monkeypatch.setattr(injector, "HAS_GUI", True)
    monkeypatch.setattr(injector.Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(injector, "_foreground_target_guard_allows_dispatch", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(injector, "try_insert_office_text", lambda *_args, **_kwargs: result)
    completed = Mock()
    text_injector = injector.TextInjector(injection_method="auto", on_injected=completed)
    with patch.object(injector, "_paste_text") as paste, patch.object(injector, "_send_input_text") as send:
        text_injector._inject_text("dictation")
    paste.assert_not_called()
    send.assert_not_called()
    completed.assert_not_called()


def test_auto_success_notifies_once_without_clipboard(monkeypatch):
    monkeypatch.setattr(injector, "HAS_GUI", True)
    monkeypatch.setattr(injector.Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(injector, "_foreground_target_guard_allows_dispatch", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        injector, "try_insert_office_text", lambda *_args, **_kwargs: office.OfficeInsertOutcome.INSERTED
    )
    completed = Mock()
    text_injector = injector.TextInjector(injection_method="auto", on_injected=completed)
    with patch.object(injector, "_paste_text") as paste, patch.object(injector, "_send_input_text") as send:
        text_injector._inject_text("dictation")
    completed.assert_called_once_with("dictation")
    paste.assert_not_called()
    send.assert_not_called()


def test_word_members_are_looked_up_once_and_checks_see_plain_values(monkeypatch):
    lookups = []

    class Pointer:
        def GetIDsOfNames(self, name):
            lookups.append(name)
            return [len(lookups)]

    monkeypatch.setattr(office._WordObject, "_member_ids", {})
    calls = []

    def call(self, member, kind, *args, returns=None):
        calls.append((self._interface, member, kind, args))
        return office._WordObject(returns, Pointer()) if returns else True

    monkeypatch.setattr(office._WordObject, "_call", call)
    for _ in range(2):
        selection = office._WordObject("Window", Pointer()).Selection
        assert selection.Application.Options.ReplaceSelection is True
        selection.TypeText("text")
    assert lookups == ["Selection", "Application", "Options", "ReplaceSelection", "TypeText"]
    # Only a call may write, and a property read never carries arguments.
    assert [call for call in calls if call[2] != 2] == [("Selection", 5, 1, ("text",))] * 2
