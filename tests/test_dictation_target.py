"""Foreground and clipboard doubles only. No desktop reads, input or real clipboard."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src import injector
from src.api.live_mic_routes import LiveMicStartCommand
from src.core.rest_contracts import RESTContractError
from src.core.ws_contracts import (
    WSContractError,
    dictation_insertion_skipped_event,
    validate_event_payload,
    version_event_payload,
)
from src.runtime import dictation_target as native, windows_clipboard_lease as clipboard, windows_editor as editor
from src.runtime.dictation_target import DictationInsertion, DictationTarget
from src.runtime.office_text_insert import OfficeInsertOutcome
from src.runtime.windows_clipboard_lease import WindowsClipboardLease

TARGET = DictationTarget(321, 134_567_890_123_456_789, 66325)
PAYLOAD = {"processId": 321, "processCreationTime100ns": 134_567_890_123_456_789, "windowHandle": 66325}


async def _start(**payload):
    data = json.dumps(payload).encode()
    request = SimpleNamespace(
        can_read_body=True,
        content_length=len(data),
        content=SimpleNamespace(read=AsyncMock(side_effect=[data, b""])),
    )
    return await LiveMicStartCommand.from_request(request, post_process=True)


@pytest.mark.asyncio
async def test_native_target_with_ptt_keeps_integer_precision_and_never_appears_in_repr():
    command = await _start(
        dictationTarget=PAYLOAD,
        pushToTalk={"gestureId": "c" * 8 + "-cccc-cccc-cccc-" + "c" * 12, "revision": 19},
    )
    assert command.dictation_target == TARGET
    assert command.push_to_talk.revision == 19
    assert command.post_process
    assert str(TARGET.process_creation_time_100ns) not in repr(command)
    assert (await _start()).dictation_target is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {**PAYLOAD, "processId": True},
        {**PAYLOAD, "processId": 2**32},
        {**PAYLOAD, "windowHandle": 0},
        {**PAYLOAD, "processCreationTime100ns": 2**64},
        {**PAYLOAD, "processCreationTime100ns": 3.14},
        {**PAYLOAD, "focusHandle": 0},
        {**PAYLOAD, "focusHandle": 2**64},
        {**PAYLOAD, "focusHandle": None},
        {**PAYLOAD, "focusHandle": True},
        {**PAYLOAD, "title": "private"},
    ],
)
async def test_malformed_or_title_bearing_target_rejected_without_echo(value):
    with pytest.raises(RESTContractError, match="^Invalid dictation target$"):
        await _start(dictationTarget=value)


@pytest.mark.parametrize("reason", ["target_changed", "clipboard_changed"])
def test_notice_is_a_closed_contract(reason):
    event = version_event_payload(dictation_insertion_skipped_event("a" * 32, reason))
    validate_event_payload(event)
    for extra in ({"processId": 1}, {"text": "words"}, {"reason": "title"}, {"transcriptId": ""}):
        with pytest.raises(WSContractError):
            validate_event_payload({**event, **extra})


@pytest.mark.parametrize(
    "failure", ["none", "shell", "self", "denied", "times", "window", "pid", "focus", "menu", "root"]
)
def test_capture_rechecks_ownership_and_releases_process_without_reading_titles(monkeypatch, failure):
    monkeypatch.setattr(native.sys, "platform", "win32")
    monkeypatch.setenv("SCRIBER_RUNTIME_MODE", "tauri-supervised")
    monkeypatch.setattr(native.os, "getppid", lambda: TARGET.process_id if failure == "shell" else 45)
    monkeypatch.setattr(native.os, "getpid", lambda: TARGET.process_id if failure == "self" else 46)
    pids = iter((321, 322 if failure == "pid" else 321))

    def owner(_window, process):
        process._obj.value = next(pids)
        return 1

    def times(_process, creation, *_unused):
        creation._obj.dwHighDateTime = TARGET.process_creation_time_100ns >> 32
        creation._obj.dwLowDateTime = TARGET.process_creation_time_100ns & 0xFFFFFFFF
        return failure != "times"

    def gui(_thread, info):
        info._obj.hwndFocus = 1200
        info._obj.flags = 4 if failure == "menu" else 0
        return failure != "focus"

    user32 = SimpleNamespace(
        GetGUIThreadInfo=gui,
        GetAncestor=Mock(return_value=123 if failure == "root" else 66325),
        GetForegroundWindow=Mock(side_effect=[66325, 66326 if failure == "window" else 66325]),
        GetWindowThreadProcessId=owner,
    )
    kernel32 = SimpleNamespace(
        OpenProcess=Mock(return_value=0 if failure == "denied" else 7),
        GetProcessTimes=times,
        CloseHandle=Mock(),
    )
    monkeypatch.setattr(native, "_windows_apis", lambda: (user32, kernel32))
    assert native.capture_dictation_target() == (replace(TARGET, focus_handle=1200) if failure == "none" else None)
    assert kernel32.CloseHandle.call_count == int(failure in {"none", "times", "window", "pid"})


def test_stop_pins_current_native_control_even_within_the_same_window(monkeypatch):
    active = replace(TARGET, focus_handle=671)
    monkeypatch.setattr(native, "capture_dictation_target", lambda: active)
    guard = DictationInsertion(replace(TARGET, focus_handle=100))
    guard.bind_stop(active)
    guard.bind_stop(TARGET)
    assert guard.allows()
    active = replace(TARGET, focus_handle=672)
    assert not guard.allows()
    assert guard.reason == "target_changed"
    guard.bind_stop(active)
    assert not guard.allows()


def test_a_handoff_already_in_progress_cannot_be_redirected(monkeypatch):
    monkeypatch.setattr(native, "capture_dictation_target", lambda: TARGET)
    guard = DictationInsertion(TARGET)
    assert guard.allows()
    guard.bind_stop(replace(TARGET, window_handle=1234))
    assert guard.target == TARGET


@pytest.fixture
def desktop(monkeypatch):
    active = SimpleNamespace(target=TARGET)
    monkeypatch.setattr(native, "capture_dictation_target", lambda: active.target)
    monkeypatch.setattr(injector.Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(injector.Config, "INJECT_METHOD", "auto")
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", False)
    monkeypatch.setattr(injector, "HAS_GUI", True)
    monkeypatch.setattr(injector, "_ACTIVE_CLIPBOARD_LEASE", None)
    monkeypatch.setattr(injector.sys, "platform", "win32")
    active.user32 = SimpleNamespace(
        SendInput=Mock(),
        GetClassNameW=Mock(return_value=0),
        GetAsyncKeyState=Mock(return_value=0),
        GetClipboardOwner=Mock(return_value=1000),
        GetOpenClipboardWindow=Mock(return_value=123),
        GetAncestor=Mock(return_value=TARGET.window_handle),
        IsWindowVisible=Mock(return_value=True),
        SetClipboardData=Mock(return_value=7),
        GetClipboardSequenceNumber=Mock(return_value=13),
    )
    active.kernel32 = SimpleNamespace(GlobalFree=Mock())
    monkeypatch.setattr(injector.ctypes, "windll", SimpleNamespace(user32=active.user32), raising=False)
    for method in (
        "_active_foreground_target_snapshot",
        "_active_window_title",
        "_windows_clipboard_set_text",
        "_send_input_text",
        "_tauri_inject_text",
        "_ensure_gui_modules",
    ):
        monkeypatch.setattr(injector, method, Mock(side_effect=pytest.fail.Exception(f"Unsafe fallback: {method}")))
    active.office = Mock(return_value=OfficeInsertOutcome.UNAVAILABLE)
    active.snapshot = Mock(return_value=injector._ClipboardSnapshot([], sequence_number=12))
    active.publish = Mock(return_value=True)
    monkeypatch.setattr(injector, "try_insert_office_text", active.office)
    monkeypatch.setattr(injector, "_windows_clipboard_snapshot", active.snapshot)

    def publish(lease):
        lease._hwnd = 1000
        lease._sequence = 13
        return active.publish()

    monkeypatch.setattr(WindowsClipboardLease, "publish", publish)
    monkeypatch.setattr("src.runtime.windows_clipboard_lease._get_win32_clipboard_apis", lambda: (active.user32,))
    monkeypatch.setattr("src.runtime.windows_editor.editor_api", lambda: active.user32)
    active.success = Mock()
    active.guard = DictationInsertion(TARGET)

    def inject(**kwargs):
        return injector.inject_text_once("speech", target_guard=active.guard, on_injected=active.success, **kwargs)

    active.inject = inject
    return active


@pytest.mark.parametrize(
    "target",
    [
        None,
        replace(TARGET, process_id=323),
        replace(TARGET, process_creation_time_100ns=22),
        replace(TARGET, window_handle=999),
    ],
)
def test_changed_generation_or_same_process_other_window_never_touches_clipboard(desktop, target):
    desktop.target = target
    assert not desktop.inject()
    desktop.target = TARGET
    assert not desktop.inject()  # A missed streamed final seals the remainder.
    assert desktop.guard.reason == ("target_unavailable" if target is None else "target_changed")
    desktop.snapshot.assert_not_called()
    desktop.office.assert_not_called()
    desktop.user32.SendInput.assert_not_called()
    desktop.success.assert_not_called()


def test_recorder_start_does_not_adopt_later_foreground(desktop):
    desktop.guard = DictationInsertion(None)
    assert not desktop.inject()
    assert desktop.guard.reason == "target_unavailable"
    desktop.snapshot.assert_not_called()
    desktop.office.assert_not_called()


@pytest.mark.parametrize("method", ["type", "sendinput", "tauri"])
def test_explicit_legacy_method_does_not_silently_switch_to_paste(desktop, method):
    assert not desktop.inject(injection_method=method)
    assert desktop.guard.reason == "method_unsupported"
    desktop.snapshot.assert_not_called()
    desktop.office.assert_not_called()
    desktop.success.assert_not_called()


def test_partial_office_insertion_never_retries_or_reports_a_clean_skip(desktop):
    desktop.office.return_value = OfficeInsertOutcome.INSERTED
    assert desktop.inject()
    desktop.target = replace(TARGET, window_handle=908)
    assert not desktop.inject()
    assert desktop.guard.reason == "insertion_unconfirmed"
    desktop.success.assert_called_once_with("speech")
    desktop.snapshot.assert_not_called()


@pytest.mark.parametrize("outcome", [OfficeInsertOutcome.UNCERTAIN, OfficeInsertOutcome.CANCELLED])
def test_uncertain_office_write_never_retries_through_paste(desktop, outcome):
    desktop.office.return_value = outcome
    assert not desktop.inject()
    assert desktop.guard.reason == "insertion_unconfirmed"
    desktop.snapshot.assert_not_called()
    desktop.success.assert_not_called()


def test_focus_loss_even_during_chord_preparation_prevents_sendinput(desktop):
    def change(_vk):
        desktop.target = replace(TARGET, window_handle=777)
        return 0

    desktop.user32.GetAsyncKeyState.side_effect = change
    assert not desktop.inject()
    assert desktop.guard.reason == "target_changed"
    desktop.user32.SendInput.assert_not_called()
    desktop.user32.SetClipboardData.assert_not_called()
    desktop.success.assert_not_called()


@pytest.mark.parametrize("early_restore", [True, False])
def test_same_target_waits_for_real_reader_and_never_uses_eager_clipboard(desktop, monkeypatch, early_restore):
    monkeypatch.setattr(injector.Config, "PASTE_ACKNOWLEDGED_RESTORE", early_restore)

    def dispatch(count, *_):
        lease = injector._ACTIVE_CLIPBOARD_LEASE
        assert lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
        return count

    desktop.user32.SendInput.side_effect = dispatch
    assert desktop.inject()
    desktop.user32.SetClipboardData.assert_called_once_with(13, 7)
    desktop.success.assert_called_once_with("speech")
    assert desktop.guard.reason is None


@pytest.mark.parametrize("early_restore", [True, False])
@pytest.mark.parametrize("async_reader", [True, False])
def test_zero_restore_delay_still_allows_one_verified_handoff(desktop, monkeypatch, early_restore, async_reader):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(clipboard, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    lease = WindowsClipboardLease(
        "test", [], target_process_id=321, restore_delay_ms=0, dictation=desktop.guard, early_restore=early_restore
    )
    lease.arm_for_paste()
    if async_reader:
        # SendInput returned before the target's message loop read the text.
        lease.finish(dispatched=True)
        clock.now += 0.02
    assert lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
    if not async_reader:
        lease.finish(dispatched=True)
    assert lease.wait_for_handoff()
    assert lease._restore_due()
    desktop.user32.SetClipboardData.assert_called_once_with(13, 7)


@pytest.mark.parametrize("dispatched", [True, False])
def test_zero_delay_without_a_reader_expires_promptly_and_cancellation_is_immediate(desktop, monkeypatch, dispatched):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(clipboard, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    lease = WindowsClipboardLease("test", [], target_process_id=321, restore_delay_ms=0, dictation=desktop.guard)
    lease.arm_for_paste()
    lease.finish(dispatched=dispatched)
    if dispatched:
        clock.now += 0.1
    assert lease._restore_due()
    assert not lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
    desktop.user32.SetClipboardData.assert_not_called()


@pytest.mark.parametrize("reader_pid", [321, 987])
def test_foreign_reader_with_changed_foreground_seals_the_lease_even_if_focus_returns(desktop, reader_pid):
    lease = WindowsClipboardLease("test", [], target_process_id=321, restore_delay_ms=1500, dictation=desktop.guard)
    lease.arm_for_paste()
    lease.finish(dispatched=True)
    desktop.target = replace(TARGET, process_id=reader_pid, window_handle=777)
    desktop.user32.GetAncestor.return_value = 777
    assert not lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, reader_pid)
    assert desktop.guard.reason == "target_changed"
    assert lease._handoff.is_set()
    assert not lease.wait_for_handoff()
    desktop.target = TARGET
    desktop.user32.GetAncestor.return_value = TARGET.window_handle
    assert not lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
    desktop.user32.SetClipboardData.assert_not_called()


def test_zero_delay_handoff_cannot_outlive_the_deadline_while_checking_focus(desktop, monkeypatch):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(clipboard, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    lease = WindowsClipboardLease("test", [], target_process_id=321, restore_delay_ms=0, dictation=desktop.guard)
    lease.arm_for_paste()
    lease.finish(dispatched=True)

    def slow_check():
        clock.now += 0.11
        return TARGET

    monkeypatch.setattr(native, "capture_dictation_target", slow_check)
    assert not lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
    desktop.user32.SetClipboardData.assert_not_called()


def test_positive_restore_delay_still_keeps_the_fallback_for_multiple_reads(desktop, monkeypatch):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(clipboard, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    lease = WindowsClipboardLease("test", [], target_process_id=321, restore_delay_ms=500, dictation=desktop.guard)
    lease.arm_for_paste()
    lease.finish(dispatched=True)
    clock.now += 0.25
    assert lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
    assert not lease._restore_due()
    clock.now += 0.25
    assert lease._restore_due()


@pytest.mark.parametrize("changed", ["GetClipboardOwner", "GetClipboardSequenceNumber"])
@pytest.mark.parametrize("partial", [False, True])
def test_newer_user_copy_before_dispatch_is_not_pasted_even_in_the_right_window(desktop, changed, partial):
    desktop.guard.delivered = partial

    def marker(name, *_):
        if name == "paste_requested":
            getattr(desktop.user32, changed).return_value = 8888

    assert not desktop.inject(on_injection_marker=marker)
    assert desktop.guard.reason == ("insertion_unconfirmed" if partial else "clipboard_changed")
    desktop.user32.SendInput.assert_not_called()
    desktop.user32.SetClipboardData.assert_not_called()
    desktop.success.assert_not_called()


@pytest.mark.parametrize("phase", ["before_publish", "before_dispatch"])
def test_lease_lost_to_a_new_copy_before_any_paste_is_a_clean_skip(desktop, monkeypatch, phase):
    def publish(lease):
        lease.status = "clipboardChangedBeforePublish" if phase == "before_publish" else "clipboardChanged"
        lease._finished.set()
        lease._dictation = None
        return phase == "before_dispatch"

    monkeypatch.setattr(WindowsClipboardLease, "publish", publish)
    assert not desktop.inject()
    assert desktop.guard.reason == "clipboard_changed"
    assert not desktop.inject()  # a later final must not retry
    assert desktop.snapshot.call_count == (3 if phase == "before_publish" else 1)
    desktop.user32.SendInput.assert_not_called()
    desktop.user32.SetClipboardData.assert_not_called()


def test_focus_loss_while_saving_the_clipboard_does_not_block_later_pastes(desktop, monkeypatch):
    leases = []

    def publish(lease):
        # The real owner thread also checks the guard and always finishes.
        leases.append(lease)
        if not lease._dictation.allows():
            lease._finished.set()
            return False
        lease._hwnd, lease._sequence = 1000, 13
        return True

    def lose_focus(**_kwargs):
        desktop.target = replace(TARGET, window_handle=999)
        return injector._ClipboardSnapshot([], sequence_number=12)

    def dispatch(count, *_):
        assert leases[-1]._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
        return count

    monkeypatch.setattr(WindowsClipboardLease, "publish", publish)
    desktop.snapshot.side_effect = lose_focus
    assert not desktop.inject()
    assert desktop.guard.reason == "target_changed"
    assert injector._ACTIVE_CLIPBOARD_LEASE is None or injector._ACTIVE_CLIPBOARD_LEASE.wait(0)

    desktop.snapshot.side_effect = None
    desktop.target = TARGET
    desktop.guard = DictationInsertion(TARGET)
    desktop.user32.SendInput.side_effect = dispatch
    assert desktop.inject()
    desktop.success.assert_called_once_with("speech")


def test_a_copy_between_save_and_publish_is_saved_again_and_the_text_still_arrives(desktop, monkeypatch):
    attempts = []

    def publish(lease):
        attempts.append(lease)
        if len(attempts) == 1:
            lease.status = "clipboardChangedBeforePublish"
            return False
        lease._hwnd, lease._sequence = 1000, 13
        return True

    def dispatch(count, *_):
        lease = injector._ACTIVE_CLIPBOARD_LEASE
        assert lease._render(desktop.user32, desktop.kernel32, lambda _: 7, 123, 321)
        return count

    monkeypatch.setattr(WindowsClipboardLease, "publish", publish)
    desktop.user32.SendInput.side_effect = dispatch
    assert desktop.inject()
    assert desktop.snapshot.call_count == 2
    desktop.user32.SendInput.assert_called_once()
    desktop.success.assert_called_once_with("speech")


@pytest.mark.parametrize("cause", ["not_saved", "busy"])
@pytest.mark.parametrize("method, browser", [("auto", True), ("auto", False), ("paste", True)])
def test_unusable_clipboard_uses_only_the_verified_browser_editor(desktop, monkeypatch, cause, method, browser):
    def direct(_text, guard, **_kwargs):
        guard.delivered = browser
        return OfficeInsertOutcome.INSERTED if browser else OfficeInsertOutcome.UNAVAILABLE

    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", True)
    desktop.target = replace(TARGET, focus_handle=101)
    desktop.guard = DictationInsertion(desktop.target)
    typed = Mock(side_effect=direct)
    monkeypatch.setattr(injector, "try_insert_chromium_text", typed)
    if cause == "not_saved":
        desktop.snapshot.return_value = injector._CLIPBOARD_ACCESS_FAILED
    else:

        def publish(lease):
            lease.status = "clipboardOpenFailed"
            return False

        monkeypatch.setattr(WindowsClipboardLease, "publish", publish)
    delivered = method == "auto" and browser
    assert desktop.inject(injection_method=method) is delivered
    assert typed.call_count == int(method == "auto")
    desktop.user32.SendInput.assert_not_called()
    if not delivered:
        assert (desktop.guard.reason, desktop.guard.detail) == (
            "insertion_unconfirmed",
            "clipboard_not_saved" if cause == "not_saved" else "clipboard_busy",
        )


@pytest.mark.parametrize("returns", [True, False])
def test_brief_focus_loss_before_the_first_write_is_ridden_out(monkeypatch, returns):
    seen = iter([None, replace(TARGET, window_handle=5)])
    monkeypatch.setattr(native, "capture_dictation_target", lambda: next(seen, TARGET if returns else None))
    monkeypatch.setattr(native, "_TARGET_SETTLE_SECONDS", 0.05)
    guard = DictationInsertion(TARGET)
    guard.settle()
    assert guard.allows() is returns
    assert guard.detail == ("" if returns else "no_focused_editor")


def test_console_window_uses_the_foreground_input_queue_and_never_runs_lines(desktop):
    def gui(thread, info):
        info._obj.hwndFocus = TARGET.window_handle
        return thread == 0

    desktop.user32.GetGUIThreadInfo = gui
    assert editor.thread_focus(desktop.user32, TARGET.window_handle, 17) == TARGET.window_handle
    assert editor.thread_focus(desktop.user32, TARGET.window_handle, 0) is None
    text = "erste Zeile\r\nzweite "
    assert editor.single_line_for_console(text, desktop.guard) == text
    desktop.user32.GetClassNameW.side_effect = lambda _hwnd, name, _size: setattr(name, "value", "ConsoleWindowClass")
    assert editor.single_line_for_console(text, desktop.guard) == "erste Zeile zweite "


def test_focus_loss_after_sendinput_during_allocation_never_releases_bytes(desktop):
    def allocate(_data):
        desktop.target = replace(TARGET, process_creation_time_100ns=23)
        return 7

    def dispatch(count, *_):
        lease = injector._ACTIVE_CLIPBOARD_LEASE
        assert not lease._render(desktop.user32, desktop.kernel32, allocate, 123, 321)
        lease._handoff.set()  # Simulate the end of the delayed owner's lifetime.
        return count

    desktop.user32.SendInput.side_effect = dispatch
    assert not desktop.inject()
    assert desktop.guard.reason == "target_changed"
    desktop.user32.SetClipboardData.assert_not_called()
    desktop.kernel32.GlobalFree.assert_called_once_with(7)
    desktop.success.assert_not_called()


def test_outsiders_early_reads_and_destroy_never_receive_the_delayed_format(desktop):
    lease = WindowsClipboardLease("test", [], target_process_id=321, restore_delay_ms=60, dictation=desktop.guard)
    api = desktop.user32
    assert not lease._render(api, desktop.kernel32, lambda _: 7, 123, 321)
    lease.arm_for_paste()
    assert not lease._render(api, desktop.kernel32, lambda _: 7)
    assert not lease._render(api, desktop.kernel32, lambda _: 7, 123, 123456)
    api.GetAncestor.return_value = 456
    assert not lease._render(api, desktop.kernel32, lambda _: 7, 123, 321)
    api.SetClipboardData.assert_not_called()
    assert desktop.guard.reason is None
    assert not lease._handoff.is_set()
    assert desktop.kernel32.GlobalFree.call_count == 4
    api.GetAncestor.return_value = TARGET.window_handle
    assert lease._render(api, desktop.kernel32, lambda _: 7, 123, 321)
    api.SetClipboardData.assert_called_once_with(13, 7)


@pytest.mark.parametrize("reader, pid", [(None, 0), (999, 9999), (123, 321), (888, 8888)])
def test_opted_in_fast_paste_releases_one_block_and_restores_without_fallback_delay(desktop, monkeypatch, reader, pid):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(clipboard, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    desktop.target = replace(TARGET, focus_handle=101)
    desktop.guard = DictationInsertion(desktop.target)
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", True)
    desktop.user32.GetOpenClipboardWindow.return_value = reader
    desktop.user32.IsWindowVisible.return_value = pid != 9999
    if reader == 999:  # Hidden broker, distinct from the visible WebView child.
        desktop.user32.GetAncestor.return_value = 999

    def dispatch(count, *_):
        lease = injector._ACTIVE_CLIPBOARD_LEASE
        assert lease._render(desktop.user32, desktop.kernel32, lambda _: 7, reader, pid)
        assert not lease._render(desktop.user32, desktop.kernel32, lambda _: 7, reader, pid)
        return count

    desktop.user32.SendInput.side_effect = dispatch
    assert desktop.inject()
    desktop.user32.SendInput.assert_called_once()
    desktop.user32.SetClipboardData.assert_called_once_with(13, 7)
    lease = injector._ACTIVE_CLIPBOARD_LEASE
    assert not lease._restore_due()
    assert 0 < lease._compute_wait_timeout_ms(now=clock.now, hard_deadline=3.0, open_clipboard_busy=False) <= 301
    # A page's paste handler may read again while it is busy.
    clock.now += 0.25
    assert not lease._restore_due()
    clock.now += 0.06
    assert lease._restore_due()


@pytest.mark.parametrize(
    "case", ["delivered", "timeout", "no_reader", "focus_changed", "new_copy", "explicit", "other_process", "read_only"]
)
def test_native_edit_only_uses_one_guarded_dispatch_and_requires_a_receipt(desktop, monkeypatch, case):
    api = desktop.user32
    desktop.target = replace(TARGET, focus_handle=101)
    desktop.guard = DictationInsertion(desktop.target)
    monkeypatch.setattr(injector.Config, "FAST_CLIPBOARD_PASTE", True)

    def owner(hwnd, pid):
        assert hwnd == 101
        pid._obj.value = TARGET.process_id + int(case == "other_process")
        return 2

    def style(hwnd, index):
        if case == "focus_changed":
            desktop.target = replace(TARGET, focus_handle=102)
        if case == "new_copy":
            api.GetClipboardSequenceNumber.return_value = 99
        return 0x50010844 if case == "read_only" else 0x50010044

    def render():
        lease = injector._ACTIVE_CLIPBOARD_LEASE
        assert lease._render(api, desktop.kernel32, lambda _: 7, 123, TARGET.process_id)

    def shortcut(count, *_):
        render()
        return count

    def paste(hwnd, message, wp, lp, _flags, timeout, _result):
        assert (hwnd, message, wp, lp) == (101, 0x0302, 0, 0)
        assert 0 < timeout <= 350
        if case == "no_reader":
            injector._ACTIVE_CLIPBOARD_LEASE._handoff.set()
        else:
            render()
        return int(case != "timeout")

    api.GetClassNameW.side_effect = lambda _hwnd, name, _size: setattr(name, "value", "Edit")
    api.GetWindowThreadProcessId = owner
    api.GetWindowLongW = style
    api.SendMessageTimeoutW = Mock(side_effect=paste)
    if case in {"explicit", "other_process", "read_only"}:
        api.SendInput.side_effect = shortcut
        assert desktop.inject(injection_method="paste" if case == "explicit" else "auto")
        api.SendInput.assert_called_once()
        api.SendMessageTimeoutW.assert_not_called()
        return
    assert desktop.inject() is (case == "delivered")
    api.SendInput.assert_not_called()
    assert api.SendMessageTimeoutW.call_count == int(case not in {"focus_changed", "new_copy"})
    assert desktop.success.call_count == int(case == "delivered")
    if case in {"focus_changed", "new_copy"}:
        api.SetClipboardData.assert_not_called()
        assert desktop.guard.reason == ("target_changed" if case == "focus_changed" else "clipboard_changed")


@pytest.mark.parametrize("case", ["no_focus", "early", "expired", "revoked", "focus", "foreign", "cancelled"])
def test_fast_paste_remains_bound_to_the_accepted_stop(desktop, monkeypatch, case):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(clipboard, "time", SimpleNamespace(perf_counter=lambda: clock.now))
    desktop.target = replace(TARGET, focus_handle=None if case == "no_focus" else 123)
    guard = DictationInsertion(desktop.target, is_revoked=lambda: case == "revoked")
    lease = WindowsClipboardLease(
        "test", [], target_process_id=321, restore_delay_ms=1500, dictation=guard, fast_paste=True
    )
    if case != "early":
        lease.arm_for_paste()
    if case == "expired":
        clock.now += 1.6
    elif case == "focus":
        desktop.target = replace(desktop.target, focus_handle=987)
    elif case == "cancelled":
        lease.finish(dispatched=False)
    reader, pid = (777, 999) if case == "foreign" else (None, 0)
    if case == "foreign":
        desktop.user32.GetAncestor.return_value = 777
    desktop.user32.GetOpenClipboardWindow.return_value = reader
    assert not lease._render(desktop.user32, desktop.kernel32, lambda _: 7, reader, pid)
    desktop.user32.SetClipboardData.assert_not_called()


class _FakeWin32ClipboardEnv:
    """Deterministic Win32 clipboard + message-queue double for host lifecycle tests."""

    def __init__(self, *, fail_create_window_times: int = 0, mutate_seq_on_restore_close: bool = False) -> None:
        import ctypes
        import threading
        from collections import deque

        self._ctypes = ctypes
        self._cond = threading.Condition()
        self._queue: deque[tuple[int, int, int, int]] = deque()
        self._wndprocs: dict[str, object] = {}
        self._hwnd_class: dict[int, str] = {}
        self._next_hwnd = 4000
        self._fail_create_window_times = fail_create_window_times
        self._mutate_seq_on_restore_close = mutate_seq_on_restore_close

        self.register_calls = 0
        self.unregister_calls = 0
        self.create_window_calls: list[int] = []
        self.destroy_window_calls = 0
        self.post_messages: list[tuple[int, int, int, int]] = []
        self.wait_timeouts: list[int] = []
        self.host_thread_ids: list[int] = []
        self.host_thread_names: list[str] = []

        self.owner_hwnd = 0
        self.open_hwnd: int | None = None
        self.sequence = 100
        self._pending_delayed_close_bump = False
        self._restoring_eager = False
        self.formats: dict[int, bytes | None] = {}
        self._allocs: dict[int, bytearray] = {}
        self._next_handle = 1
        self._buffers: dict[int, object] = {}

        class _WNDCLASS:
            def __init__(self, lpfnWndProc=None, hInstance=None, lpszClassName=None):
                self.lpfnWndProc = lpfnWndProc
                self.hInstance = hInstance
                self.lpszClassName = lpszClassName

        self.WNDCLASS = _WNDCLASS
        self.wndproc_type = lambda fn: fn

        env = self

        class _User32:
            def RegisterClassW(self, def_ptr):
                defn = def_ptr._obj
                env.register_calls += 1
                env._wndprocs[defn.lpszClassName] = defn.lpfnWndProc
                return env.register_calls

            def UnregisterClassW(self, class_name, _instance):
                env.unregister_calls += 1
                env._wndprocs.pop(class_name, None)
                return True

            def CreateWindowExW(self, _ex, class_name, _title, _style, _x, _y, _w, _h, parent, _menu, _inst, _param):
                env.create_window_calls.append(parent)
                if env._fail_create_window_times > 0:
                    env._fail_create_window_times -= 1
                    return 0
                hwnd = env._next_hwnd
                env._next_hwnd += 1
                env._hwnd_class[hwnd] = class_name
                return hwnd

            def DestroyWindow(self, hwnd):
                env.destroy_window_calls += 1
                env._hwnd_class.pop(hwnd, None)
                return True

            def OpenClipboard(self, hwnd):
                with env._cond:
                    if env.open_hwnd is not None:
                        return False
                    env.open_hwnd = hwnd
                    return True

            def CloseClipboard(self):
                with env._cond:
                    env.open_hwnd = None
                    if env._pending_delayed_close_bump:
                        env._pending_delayed_close_bump = False
                        env.sequence += 1
                    elif env._restoring_eager:
                        env._restoring_eager = False
                        if env._mutate_seq_on_restore_close:
                            env.sequence += 1
                    return True

            def EmptyClipboard(self):
                with env._cond:
                    env.owner_hwnd = env.open_hwnd or 0
                    env.formats.clear()
                    env.sequence += 1
                    env.host_thread_ids.append(threading.get_ident())
                    env.host_thread_names.append(threading.current_thread().name)
                    return True

            def SetClipboardData(self, fmt, handle):
                with env._cond:
                    if handle is None:
                        env.formats[fmt] = None
                        env._pending_delayed_close_bump = True
                        env.sequence += 1
                        return 1
                    buf = env._buffers.get(handle)
                    env.formats[fmt] = bytes(buf.raw) if buf is not None else b""
                    env._restoring_eager = True
                    env.sequence += 1
                    return handle

            def IsClipboardFormatAvailable(self, fmt):
                return fmt in env.formats

            def GetClipboardOwner(self):
                return env.owner_hwnd

            def GetOpenClipboardWindow(self):
                return env.open_hwnd or 0

            def GetClipboardSequenceNumber(self):
                return env.sequence

            def GetWindowThreadProcessId(self, _hwnd, pid_ptr):
                pid_ptr._obj.value = 321
                return 1

            def GetClassNameW(self, _hwnd, buf, _size):
                buf.value = "Edit"
                return 4

            def GetAncestor(self, _hwnd, _flags):
                return TARGET.window_handle

            def IsWindowVisible(self, _hwnd):
                return True

            def PostMessageW(self, hwnd, msg, wparam, lparam):
                with env._cond:
                    env.post_messages.append((hwnd, msg, wparam, lparam))
                    env._queue.append((hwnd, msg, wparam, lparam))
                    env._cond.notify_all()
                return True

            def PeekMessageW(self, msg_ptr, _hwnd, _fmin, _fmax, _remove):
                with env._cond:
                    if not env._queue:
                        return False
                    hwnd, message, wparam, lparam = env._queue.popleft()
                msg = msg_ptr._obj
                msg.hWnd = hwnd
                msg.message = message
                msg.wParam = wparam
                msg.lParam = lparam
                return True

            def TranslateMessage(self, _msg_ptr):
                return True

            def DispatchMessageW(self, msg_ptr):
                msg = msg_ptr._obj
                class_name = env._hwnd_class.get(msg.hWnd)
                wndproc = env._wndprocs.get(class_name) if class_name else None
                if wndproc is not None:
                    return wndproc(msg.hWnd, msg.message, msg.wParam, msg.lParam)
                return 0

            def DefWindowProcW(self, _hwnd, _msg, _wparam, _lparam):
                return 0

            def MsgWaitForMultipleObjectsEx(self, _count, _handles, timeout_ms, _mask, _flags):
                with env._cond:
                    env.wait_timeouts.append(timeout_ms)
                    if not env._queue:
                        wait_secs = None if timeout_ms == clipboard._INFINITE else min(timeout_ms / 1000.0, 0.25)
                        env._cond.wait(timeout=wait_secs)
                return 0

        class _Kernel32:
            def GetModuleHandleW(self, _name):
                return 1

            def GlobalAlloc(self, _flags, size):
                handle = env._next_handle
                env._next_handle += 1
                env._buffers[handle] = env._ctypes.create_string_buffer(size)
                return handle

            def GlobalLock(self, handle):
                buf = env._buffers.get(handle)
                return env._ctypes.addressof(buf) if buf is not None else 0

            def GlobalUnlock(self, _handle):
                return True

            def GlobalFree(self, handle):
                env._buffers.pop(handle, None)
                return 0

        self.user32 = _User32()
        self.kernel32 = _Kernel32()

    def apis(self):
        return (self.user32, self.kernel32, self.WNDCLASS, self.wndproc_type, ())


def test_persistent_clipboard_host_reuses_thread_and_window_and_wakes_on_finish(monkeypatch):
    import ctypes as real_ctypes
    import time as real_time

    env = _FakeWin32ClipboardEnv()
    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard, "_get_win32_clipboard_apis", env.apis)
    monkeypatch.setattr(clipboard.ctypes, "byref", lambda obj: SimpleNamespace(_obj=obj))
    try:
        restored_sequences: list[int] = []
        for idx in range(3):
            lease = WindowsClipboardLease(
                f"utterance-{idx}",
                [(13, b"o\x00l\x00d\x00\x00\x00")],
                target_process_id=321,
                restore_delay_ms=1500,
                expected_sequence=env.sequence,
                on_restored=restored_sequences.append,
            )
            assert lease.publish()
            started_finish = real_time.perf_counter()
            lease.finish(dispatched=False)
            assert lease.wait(15.0)
            assert (real_time.perf_counter() - started_finish) < 0.25
            assert lease.status == "fallbackDelay"
            assert lease.restored_sequence == env.sequence

        assert env.register_calls == 1
        assert env.create_window_calls == [-3]
        assert env.destroy_window_calls == 0
        assert len(set(env.host_thread_ids)) == 1
        assert set(env.host_thread_names) == {"scriber-clipboard-lease-host"}
        assert len(restored_sequences) == 3
        assert any(msg == clipboard._WM_SCRIBER_WAKE for _, msg, _, _ in env.post_messages)
        # Allow the host loop to return to idle and verify INFINITE wait.
        deadline = real_time.perf_counter() + 0.5
        while clipboard._INFINITE not in env.wait_timeouts and real_time.perf_counter() < deadline:
            real_time.sleep(0.005)
        assert clipboard._INFINITE in env.wait_timeouts
    finally:
        clipboard._reset_clipboard_lease_host()
        monkeypatch.setattr(clipboard.ctypes, "byref", real_ctypes.byref)


def test_post_restore_sequence_not_recorded_when_clipboard_changes_across_close(monkeypatch):
    env = _FakeWin32ClipboardEnv(mutate_seq_on_restore_close=True)
    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard, "_get_win32_clipboard_apis", env.apis)
    monkeypatch.setattr(clipboard.ctypes, "byref", lambda obj: SimpleNamespace(_obj=obj))
    try:
        recorded: list[int] = []
        lease = WindowsClipboardLease(
            "utterance",
            [(13, b"o\x00l\x00d\x00\x00\x00")],
            target_process_id=321,
            restore_delay_ms=1500,
            expected_sequence=env.sequence,
            on_restored=recorded.append,
        )
        assert lease.publish()
        lease.finish(dispatched=False)
        assert lease.wait(15.0)
        assert lease.status == "fallbackDelay"
        assert lease.restored_sequence is None
        assert recorded == []
    finally:
        clipboard._reset_clipboard_lease_host()


def test_persistent_host_serializes_concurrent_leases_and_recovers_from_creation_failure(monkeypatch):
    import threading

    env = _FakeWin32ClipboardEnv(fail_create_window_times=1)
    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard, "_get_win32_clipboard_apis", env.apis)
    monkeypatch.setattr(clipboard.ctypes, "byref", lambda obj: SimpleNamespace(_obj=obj))
    try:
        # First publish fails CreateWindowExW and fails closed without breaking future publishes.
        failed = WindowsClipboardLease("first", [], target_process_id=321, restore_delay_ms=100)
        assert not failed.publish()
        assert failed.status == "clipboardOwnerCreationFailed"

        # Next publish lazily recreates the host and succeeds.
        lease1 = WindowsClipboardLease("second", [(13, b"a\x00\x00\x00")], target_process_id=321, restore_delay_ms=1500)
        lease2 = WindowsClipboardLease("third", [(13, b"b\x00\x00\x00")], target_process_id=321, restore_delay_ms=1500)
        assert lease1.publish()

        lease2_published = threading.Event()

        def publish_second():
            if lease2.publish():
                lease2_published.set()

        t = threading.Thread(target=publish_second, daemon=True)
        t.start()
        # Lease 2 must wait until lease 1 finishes before owning the window.
        assert not lease2_published.wait(0.03)
        lease1.finish(dispatched=False)
        assert lease1.wait(15.0)
        assert lease2_published.wait(15.0)
        lease2.finish(dispatched=False)
        assert lease2.wait(15.0)
        t.join(1.0)
        assert env.register_calls == 2  # 1 failed creation + 1 recovered host
        assert len(set(env.host_thread_ids)) == 1
    finally:
        clipboard._reset_clipboard_lease_host()


@pytest.mark.parametrize("user_copy", [True, False])
def test_fast_paste_waits_for_release_and_restores_image_and_text_unless_replaced(monkeypatch, user_copy):
    env = _FakeWin32ClipboardEnv()
    target = replace(TARGET, focus_handle=123)
    monkeypatch.setattr(native, "capture_dictation_target", lambda: target)
    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard, "_get_win32_clipboard_apis", env.apis)
    monkeypatch.setattr(clipboard.ctypes, "byref", lambda obj: SimpleNamespace(_obj=obj))
    original = {13: b"old text", 8: b"dib", 17: b"dib5", 0xC123: b"png"}
    try:
        lease = WindowsClipboardLease(
            "dictated",
            list(original.items()),
            target_process_id=321,
            restore_delay_ms=1500,
            expected_sequence=env.sequence,
            dictation=DictationInsertion(target),
            fast_paste=True,
        )
        assert lease.publish()
        assert lease.arm_dictation_paste()
        lease.finish(dispatched=True)
        env.open_hwnd = 0  # OpenClipboard(NULL) still holds the clipboard lock.
        env.user32.PostMessageW(lease._hwnd, clipboard._WM_RENDERFORMAT, clipboard._CF_UNICODETEXT, 0)
        assert lease.wait_for_handoff()
        assert env.formats[13] == "dictated\0".encode("utf-16-le")
        if user_copy:
            env.sequence += 1
            env.formats = {13: b"new copy"}
        env.open_hwnd = None
        assert lease.wait(15.0)
        assert env.formats == ({13: b"new copy"} if user_copy else original)
        assert lease.status == ("clipboardChanged" if user_copy else "fastPaste")
    finally:
        clipboard._reset_clipboard_lease_host()


def test_persistent_host_routes_render_format_retries_busy_restore_and_recovers_after_exit(monkeypatch):
    import time as real_time

    env = _FakeWin32ClipboardEnv()
    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    monkeypatch.setattr(clipboard, "_get_win32_clipboard_apis", env.apis)
    monkeypatch.setattr(clipboard.ctypes, "byref", lambda obj: SimpleNamespace(_obj=obj))
    try:
        lease = WindowsClipboardLease(
            "dictated",
            [(13, b"p\x00r\x00e\x00v\x00\x00\x00")],
            target_process_id=321,
            restore_delay_ms=1500,
            expected_sequence=env.sequence,
        )
        assert lease.publish()
        lease.arm_for_paste()
        # Simulate target Edit control opening the clipboard and requesting delayed CF_UNICODETEXT.
        env.open_hwnd = 999
        env.user32.PostMessageW(lease._hwnd, clipboard._WM_RENDERFORMAT, clipboard._CF_UNICODETEXT, 0)
        assert lease.wait_for_handoff()
        # While consumer holds the clipboard open, finish() triggers a 2 ms busy retry instead of blocking.
        lease.finish(dispatched=True)
        deadline = real_time.perf_counter() + 0.5
        while 2 not in env.wait_timeouts and real_time.perf_counter() < deadline:
            real_time.sleep(0.002)
        assert 2 in env.wait_timeouts
        # Releasing the clipboard lets the host restore immediately.
        env.open_hwnd = None
        assert lease.wait(15.0)
        assert lease.status == "consumerAcknowledged"

        # Simulate unexpected host thread exit; next publish must lazily recreate the host.
        host = clipboard._CLIPBOARD_LEASE_HOST
        assert host is not None
        host.shutdown()
        assert not host.is_alive()

        lease2 = WindowsClipboardLease(
            "recovered",
            [(13, b"p\x00r\x00e\x00v\x00\x00\x00")],
            target_process_id=321,
            restore_delay_ms=1500,
            expected_sequence=env.sequence,
        )
        assert lease2.publish()
        lease2.finish(dispatched=False)
        assert lease2.wait(15.0)
        assert lease2.status == "fallbackDelay"
        assert env.register_calls == 2
    finally:
        clipboard._reset_clipboard_lease_host()
