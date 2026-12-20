import math
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import pytest

from src import injector
from src.runtime import office_text_insert as office, windows_editor


@pytest.mark.skipif(sys.platform != "win32", reason="Requires native Windows BSTR allocation")
def test_office_unicode_variant_preserves_text_after_surrogate_pair():
    text = "Grüße 👋 und weiter"
    assert office._unicode_variant(text).value == text


@pytest.mark.parametrize("focused", [None, 42, 71])
def test_office_preparation_loads_only_bindings_for_the_original_editor(monkeypatch, focused):
    load = Mock()
    editor = SimpleNamespace(root=focused) if focused else None
    monkeypatch.setattr(office, "_user32", Mock())
    monkeypatch.setattr(office, "_focused_editor", Mock(return_value=editor))
    monkeypatch.setattr(office, "_native_bindings", load)
    monkeypatch.setattr(office, "_native_window", lambda *_: pytest.fail("document access during recording"))
    office.prepare_office_insert(42)
    assert load.call_count == int(focused == 42)


def test_failed_preparation_does_not_prevent_later_insertion(monkeypatch):
    load = Mock(side_effect=[ImportError("optional dependency"), object()])
    monkeypatch.setattr(office, "_user32", Mock())
    monkeypatch.setattr(office, "_focused_editor", Mock(return_value=SimpleNamespace(root=42)))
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
    messages: list[int] = []
    chunks: list[list[int]] = []
    current_chunk: list[int] = []

    def post(hwnd, message, unit, repeat):
        assert hwnd == 2
        assert message == 0x0102 and repeat == 1
        messages.append(unit)
        current_chunk.append(unit)
        return 1

    def send(hwnd, message, wparam, lparam, flags, timeout, _result):
        assert hwnd == 2
        assert message == 0x0000 and wparam == 0 and lparam == 0
        assert flags & 0x22 == 0x22 and 0 < timeout <= 250
        chunks.append(list(current_chunk))
        current_chunk.clear()
        return 1

    api = SimpleNamespace(
        PostMessageW=Mock(side_effect=post),
        SendMessageTimeoutW=Mock(side_effect=send),
    )
    progress = Mock()
    monkeypatch.setattr(office, "_automation_client", lambda: client)
    monkeypatch.setattr(office, "_automation_interfaces", lambda: uia)
    monkeypatch.setattr(office, "_user32", lambda: api)

    def insert(marker=None, *, text="ABC", still_focused=None, on_progress=None):
        result = office._insert_into_window(
            window,
            text,
            editor=office._EditorIdentity(1, 2, 7, "opusapp"),
            still_focused=still_focused or (lambda: True),
            on_marker=marker,
            on_progress=on_progress or progress,
        )
        window.Selection.TypeText.assert_not_called()
        return result

    return SimpleNamespace(
        field=field,
        value=value,
        api=api,
        messages=messages,
        chunks=chunks,
        progress=progress,
        insert=insert,
    )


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
    comment.api.PostMessageW.assert_not_called()
    comment.api.SendMessageTimeoutW.assert_not_called()


def test_comment_write_with_unknown_result_is_terminal(comment):
    comment.value.SetValue.side_effect = OSError("disconnected")
    assert comment.insert() is office.OfficeInsertOutcome.UNCERTAIN
    comment.value.SetValue.assert_called_once_with("ABC")
    comment.api.PostMessageW.assert_not_called()
    comment.api.SendMessageTimeoutW.assert_not_called()


def test_comment_losing_focus_mid_insert_keeps_existing_draft_and_stops_immediately(comment):
    comment.field.CurrentAutomationId = "postEditor_test"
    comment.value.CurrentValue = "Before and after"
    chunk_size = windows_editor._CHAR_CHUNK_SIZE
    send = comment.api.SendMessageTimeoutW.side_effect

    def lose_focus_after_first_chunk(*args):
        comment.field.CurrentHasKeyboardFocus = False
        return send(*args)

    comment.api.SendMessageTimeoutW.side_effect = lose_focus_after_first_chunk
    assert comment.insert(text="A" * (chunk_size + 5)) is office.OfficeInsertOutcome.UNCERTAIN
    assert comment.api.PostMessageW.call_count == chunk_size
    assert comment.api.SendMessageTimeoutW.call_count == 1
    assert comment.progress.call_count == 1
    comment.value.SetValue.assert_not_called()


def test_non_empty_comment_surrogate_pair_on_chunk_boundary_stays_in_one_chunk(comment):
    comment.field.CurrentAutomationId = "postEditor_test"
    comment.value.CurrentValue = "Existing draft"
    chunk_size = windows_editor._CHAR_CHUNK_SIZE
    text = ("A" * (chunk_size - 1)) + "😀Z"
    assert comment.insert(text=text) is office.OfficeInsertOutcome.INSERTED
    actual = b"".join(unit.to_bytes(2, "little") for unit in comment.messages).decode("utf-16-le")
    assert actual == text
    assert len(comment.chunks) == 2
    assert len(comment.chunks[0]) == chunk_size + 1
    assert comment.chunks[0][-2:] == [0xD83D, 0xDE00]
    assert comment.chunks[1] == [ord("Z")]
    assert comment.progress.call_count == 2
    comment.value.SetValue.assert_not_called()


@pytest.mark.parametrize("failure", ["post_failure", "timeout"])
def test_non_empty_comment_failure_seals_without_renewing_progress(comment, failure):
    comment.field.CurrentAutomationId = "postEditor_test"
    comment.value.CurrentValue = "Existing draft"
    if failure == "post_failure":
        post = comment.api.PostMessageW.side_effect
        comment.api.PostMessageW.side_effect = lambda *args: 0 if comment.messages else post(*args)
    else:
        comment.api.SendMessageTimeoutW.side_effect = None
        comment.api.SendMessageTimeoutW.return_value = 0
    assert comment.insert(text="ABC") is office.OfficeInsertOutcome.UNCERTAIN
    comment.progress.assert_not_called()
    comment.value.SetValue.assert_not_called()


def test_non_empty_comment_150_chars_scales_focus_checks_and_barriers_by_chunk_count(comment):
    comment.field.CurrentAutomationId = "postEditor_test"
    comment.value.CurrentValue = "Existing draft"
    focus_prop = PropertyMock(return_value=True)
    type(comment.field).CurrentHasKeyboardFocus = focus_prop
    still_focused = Mock(return_value=True)
    text = "a" * 150
    expected_chunks = math.ceil(len(text) / windows_editor._CHAR_CHUNK_SIZE)
    assert comment.insert(text=text, still_focused=still_focused) is office.OfficeInsertOutcome.INSERTED
    assert comment.api.PostMessageW.call_count == 150
    assert comment.api.SendMessageTimeoutW.call_count == expected_chunks
    assert comment.progress.call_count == expected_chunks
    # 1 preflight CurrentHasKeyboardFocus check + 1 per chunk
    assert focus_prop.call_count == 1 + expected_chunks
    # 2 preflight still_focused checks + 1 per chunk
    assert still_focused.call_count == 2 + expected_chunks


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
