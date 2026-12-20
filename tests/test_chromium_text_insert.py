"""Windows editor doubles. All messages and focus queries stay inside the test."""

import math
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import injector
from src.runtime import dictation_target, windows_editor
from src.runtime.dictation_target import DictationInsertion, DictationTarget
from src.runtime.office_text_insert import OfficeInsertOutcome

TARGET = DictationTarget(321, 134_567_890_123_456_789, 66325)


@pytest.fixture
def editor(monkeypatch):
    state = SimpleNamespace(
        target=TARGET,
        guard=DictationInsertion(TARGET),
        root_class="Chrome_WidgetWin_1",
        focus=TARGET.window_handle,
        focus_pid=TARGET.process_id,
        flags=0,
        revoked=False,
        messages=[],
        chunks=[],
        current_chunk=[],
    )
    state.guard.is_revoked = lambda: state.revoked

    def class_name(window, buffer, _capacity):
        buffer.value = state.root_class if window == TARGET.window_handle else "Chrome_RenderWidgetHostHWND"
        return len(buffer.value)

    def owner(window, pid):
        pid._obj.value = TARGET.process_id if window == TARGET.window_handle else state.focus_pid
        return 7

    def thread_info(_thread, info):
        info._obj.hwndFocus = state.focus
        info._obj.hwndActive = TARGET.window_handle
        info._obj.flags = state.flags
        return True

    def post(root, message, unit, repeat):
        assert root == TARGET.window_handle
        assert message == 0x0102 and repeat == 1
        state.messages.append(unit)
        state.current_chunk.append(unit)
        return 1

    def send(root, message, wparam, lparam, flags, timeout, _result):
        assert root == TARGET.window_handle
        assert message == 0x0000 and wparam == 0 and lparam == 0
        assert flags & 0x22 == 0x22 and 0 < timeout <= 250
        state.chunks.append(list(state.current_chunk))
        state.current_chunk.clear()
        return 1

    state.api = SimpleNamespace(
        GetWindowThreadProcessId=Mock(side_effect=owner),
        GetGUIThreadInfo=Mock(side_effect=thread_info),
        GetAncestor=Mock(return_value=TARGET.window_handle),
        GetClassNameW=Mock(side_effect=class_name),
        PostMessageW=Mock(side_effect=post),
        SendMessageTimeoutW=Mock(side_effect=send),
    )
    state.capture_target = Mock(side_effect=lambda: state.target)
    state.success = Mock()
    state.paste = Mock(return_value=True)
    state.office = Mock(return_value=OfficeInsertOutcome.UNAVAILABLE)
    monkeypatch.setattr(windows_editor, "editor_api", lambda: state.api)
    monkeypatch.setattr(windows_editor.sys, "platform", "win32")
    monkeypatch.setattr(dictation_target, "capture_dictation_target", state.capture_target)
    monkeypatch.setattr(injector.Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", False)
    monkeypatch.setattr(injector, "HAS_GUI", True)
    monkeypatch.setattr(injector, "try_insert_office_text", state.office)
    monkeypatch.setattr(injector, "_paste_text", state.paste)

    def inject(text="Hello", method="auto", marker=None):
        return injector.inject_text_once(
            text,
            target_guard=state.guard,
            injection_method=method,
            on_injected=state.success,
            on_injection_marker=marker,
        )

    state.inject = inject
    return state


@pytest.mark.parametrize("focus", [TARGET.window_handle, 161])
def test_browser_and_electron_dispatch_to_verified_host_without_clipboard_or_submit(editor, focus):
    editor.focus = focus
    text = "Köln – Grüße 😀\r\nZwei\nDrei\rVier\tEnde. "
    markers = []
    assert editor.inject(text, marker=markers.append)
    actual = b"".join(unit.to_bytes(2, "little") for unit in editor.messages).decode("utf-16-le")
    assert actual == "Köln – Grüße 😀\u2028Zwei\u2028Drei\u2028Vier    Ende. "
    assert not any(unit < 32 or unit == 127 for unit in editor.messages)
    assert markers == ["injection_target_validated", "paste_requested", "paste"]
    editor.success.assert_called_once_with(text)
    editor.paste.assert_not_called()


@pytest.mark.parametrize("root_class", ["XLMAIN", "Notepad", "Chrome_WidgetWin_0", "Other"])
def test_other_windows_keep_the_existing_guarded_paste(editor, root_class):
    editor.root_class = root_class
    assert editor.inject()
    editor.paste.assert_called_once()
    editor.api.SendMessageTimeoutW.assert_not_called()


def test_explicit_paste_does_not_change_methods(editor):
    assert editor.inject(method="paste")
    editor.paste.assert_called_once()
    editor.office.assert_not_called()
    editor.api.GetClassNameW.assert_not_called()


@pytest.mark.parametrize("fast", [False, True])
def test_native_office_insertion_is_still_first(editor, monkeypatch, fast):
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", fast)
    editor.target = replace(TARGET, focus_handle=editor.focus)
    editor.guard = DictationInsertion(editor.target)
    editor.office.return_value = OfficeInsertOutcome.INSERTED
    assert editor.inject()
    editor.paste.assert_not_called()
    editor.api.GetClassNameW.assert_not_called()


def test_legacy_client_without_focus_retains_direct_browser_delivery(editor, monkeypatch):
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", True)
    assert editor.inject("A")
    assert editor.messages == [ord("A")]
    editor.paste.assert_not_called()


@pytest.mark.parametrize("root_class", ["Chrome_WidgetWin_1", "WinUIDesktopWin32WindowClass", "Other"])
@pytest.mark.parametrize("delivered", [True, False])
def test_fast_paste_sends_one_block_and_never_retypes_an_uncertain_paste(editor, monkeypatch, root_class, delivered):
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", True)
    editor.guard = DictationInsertion(replace(TARGET, focus_handle=editor.focus))
    editor.target = editor.guard.target
    editor.root_class = root_class
    editor.paste.return_value = delivered
    text = "Köln – Grüße 😀\r\nZweite Zeile"
    assert editor.inject(text) is delivered
    editor.paste.assert_called_once()
    assert editor.paste.call_args.args == (text,)
    assert editor.paste.call_args.kwargs["target_guard"] is editor.guard
    editor.api.SendMessageTimeoutW.assert_not_called()
    assert editor.guard.reason == (None if delivered else "insertion_unconfirmed")


def test_control_characters_cannot_become_commands(editor):
    assert editor.inject("A\x00\x08\x1b\x7fB")
    assert editor.messages == [ord("A"), ord("B")]
    editor.paste.assert_not_called()


def test_focus_change_inside_native_inspection_stops_before_first_character(editor):
    focus = editor.api.GetGUIThreadInfo.side_effect

    def switch_after_preflight(*args):
        if editor.api.GetGUIThreadInfo.call_count == 2:
            editor.target = replace(TARGET, window_handle=999)
        return focus(*args)

    editor.api.GetGUIThreadInfo.side_effect = switch_after_preflight
    assert not editor.inject()
    assert editor.guard.reason == "target_changed"
    editor.api.SendMessageTimeoutW.assert_not_called()
    editor.paste.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "foreign", "other_root", "menu", "no_thread"])
def test_no_browser_write_when_focused_control_is_not_the_verified_editor(editor, case):
    editor.focus = 124
    if case == "missing":
        editor.focus = None
    if case == "foreign":
        editor.focus_pid += 1
    if case == "other_root":
        editor.api.GetAncestor.return_value = 456
    if case == "menu":
        editor.flags = 4
    if case == "no_thread":
        editor.api.GetGUIThreadInfo.side_effect = None
        editor.api.GetGUIThreadInfo.return_value = False
    assert not editor.inject()
    assert editor.guard.reason == "target_unavailable"
    editor.paste.assert_not_called()
    editor.api.SendMessageTimeoutW.assert_not_called()


def test_rechecks_window_after_last_marker_before_native_message(editor):
    def marker(name):
        if name == "paste_requested":
            editor.target = replace(TARGET, window_handle=999)

    assert not editor.inject(marker=marker)
    assert editor.guard.reason == "target_changed"
    editor.api.SendMessageTimeoutW.assert_not_called()
    editor.paste.assert_not_called()


@pytest.mark.parametrize(
    "change",
    ["window", "pid", "generation", "focus", "deleted", "menu", "post_failure", "timeout", "error"],
)
def test_interrupted_native_delivery_seals_the_rest_without_retry(editor, change):
    post = editor.api.PostMessageW.side_effect
    send = editor.api.SendMessageTimeoutW.side_effect
    chunk_size = windows_editor._CHAR_CHUNK_SIZE
    text = "H" + ("a" * (chunk_size + 5))

    def interrupt_post(*args):
        if change == "post_failure" and editor.messages:
            return 0
        if len(editor.messages) >= chunk_size:
            pytest.fail("another character posted after the target changed")
        return post(*args)

    def interrupt_send(*args):
        if change == "timeout":
            return 0
        if change == "error":
            raise OSError("private input")
        if change == "window":
            editor.target = replace(TARGET, window_handle=12)
        if change == "pid":
            editor.target = replace(TARGET, process_id=33)
        if change == "generation":
            editor.target = replace(TARGET, process_creation_time_100ns=22)
        if change == "focus":
            editor.focus = 300
        if change == "menu":
            editor.flags = 4
        if change == "deleted":
            editor.revoked = True
        return send(*args)

    editor.api.PostMessageW.side_effect = interrupt_post
    editor.api.SendMessageTimeoutW.side_effect = interrupt_send
    assert not editor.inject(text)
    assert editor.guard.delivered is True
    assert editor.guard.reason == "insertion_unconfirmed"
    editor.target = TARGET
    editor.focus = TARGET.window_handle
    editor.flags = 0
    editor.revoked = False
    assert not editor.inject("Retry")
    expected_count = 1 if change == "post_failure" else chunk_size
    assert len(editor.messages) == expected_count
    assert editor.messages[0] == ord("H")
    editor.success.assert_not_called()
    editor.paste.assert_not_called()


@pytest.mark.parametrize("failure", ["post", "timeout"])
def test_timeout_or_post_failure_on_first_chunk_never_falls_through_to_paste(editor, failure):
    if failure == "post":
        editor.api.PostMessageW.side_effect = None
        editor.api.PostMessageW.return_value = 0
    else:
        editor.api.SendMessageTimeoutW.side_effect = None
        editor.api.SendMessageTimeoutW.return_value = 0
    assert not editor.inject()
    assert editor.guard.reason == "insertion_unconfirmed"
    assert editor.guard.delivered is (failure == "timeout")
    editor.paste.assert_not_called()
    editor.success.assert_not_called()


def test_surrogate_pair_on_chunk_boundary_stays_in_one_chunk(editor):
    chunk_size = windows_editor._CHAR_CHUNK_SIZE
    text = ("A" * (chunk_size - 1)) + "😀Z"
    assert editor.inject(text)
    actual = b"".join(unit.to_bytes(2, "little") for unit in editor.messages).decode("utf-16-le")
    assert actual == text
    assert len(editor.chunks) == 2
    assert len(editor.chunks[0]) == chunk_size + 1
    assert editor.chunks[0][-2:] == [0xD83D, 0xDE00]
    assert editor.chunks[1] == [ord("Z")]


def test_150_char_dictation_scales_verification_and_barriers_by_chunk_count(editor):
    text = "a" * 150
    expected_chunks = math.ceil(len(text) / windows_editor._CHAR_CHUNK_SIZE)
    assert editor.inject(text)
    assert editor.api.PostMessageW.call_count == 150
    assert editor.api.SendMessageTimeoutW.call_count == expected_chunks
    # 1 preflight _browser_focus + 1 per chunk
    assert editor.api.GetGUIThreadInfo.call_count == 1 + expected_chunks
    # 1 entry guard.allows() in _inject_dictation + 1 per chunk
    assert editor.capture_target.call_count == 1 + expected_chunks
