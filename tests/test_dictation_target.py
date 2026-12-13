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
from src.runtime import dictation_target as native, windows_clipboard_lease as clipboard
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
    desktop.snapshot.assert_called_once()
    desktop.user32.SendInput.assert_not_called()
    desktop.user32.SetClipboardData.assert_not_called()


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
