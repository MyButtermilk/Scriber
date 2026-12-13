import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import src.desktop_notification as desktop_notification
from src.runtime.task_supervisor import AsyncTaskSupervisor
from src.web_api_runtime_diagnostics import _WebApiRuntimeDiagnosticsMixin


def test_fallback_notification_uses_bounded_shell_command(monkeypatch):
    call_shell = Mock(return_value={"success": True, "payload": {"accepted": True}})
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)

    assert desktop_notification.show_post_processing_fallback_notification(
        "cerebras/gemma-4-31b",
        "minimax/minimax-m3",
        "post-processing-fallback:session-1",
    )
    call_shell.assert_called_once_with(
        "postProcessingFallbackNotify",
        {
            "eventId": "post-processing-fallback:session-1",
            "primaryModel": "cerebras/gemma-4-31b",
            "fallbackModel": "minimax/minimax-m3",
        },
        timeout_seconds=0.6,
    )


def test_fallback_notification_fails_closed_without_shell_or_valid_ack(monkeypatch):
    call_shell = Mock()
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: False)

    assert not desktop_notification.show_post_processing_fallback_notification(
        "primary/model", "fallback/model", "fallback:1"
    )
    call_shell.assert_not_called()

    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    call_shell.return_value = {"success": True, "payload": {"accepted": False}}
    assert not desktop_notification.show_post_processing_fallback_notification(
        "primary/model", "fallback/model", "fallback:1"
    )

    call_shell.side_effect = TimeoutError("fixture")
    assert not desktop_notification.show_post_processing_fallback_notification(
        "primary/model", "fallback/model", "fallback:1"
    )


def test_expired_desktop_fallback_notification_never_enters_shell_ipc(monkeypatch):
    call_shell = Mock()
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)
    monkeypatch.setattr(desktop_notification.time, "monotonic", lambda: 10.0)

    assert not desktop_notification.show_post_processing_fallback_notification(
        "primary/model",
        "fallback/model",
        "post-processing-fallback:session-2",
        deadline_monotonic=9.0,
    )
    call_shell.assert_not_called()


@pytest.mark.asyncio
async def test_async_desktop_request_sets_deadline_before_executor_submission(monkeypatch):
    captured_deadlines: list[float] = []

    def accepted(_primary, _fallback, _event_id, *, deadline_monotonic):
        captured_deadlines.append(deadline_monotonic)
        return True

    monkeypatch.setattr(desktop_notification, "show_post_processing_fallback_notification", accepted)
    started = time.monotonic()

    assert await desktop_notification.request_post_processing_fallback_notification(
        "primary/model",
        "fallback/model",
        "post-processing-fallback:session-3",
    )
    assert len(captured_deadlines) == 1
    assert started < captured_deadlines[0] <= started + 1.0


def test_live_mic_error_notification_uses_bounded_shell_command(monkeypatch):
    call_shell = Mock(return_value={"success": True, "payload": {"accepted": True}})
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)

    assert desktop_notification.show_live_mic_error_notification(
        "live-mic-error:session-1",
        "transient_network",
    )
    call_shell.assert_called_once_with(
        "liveMicErrorNotify",
        {
            "eventId": "live-mic-error:session-1",
            "category": "transient_network",
        },
        timeout_seconds=0.6,
    )


def test_live_mic_error_notification_fails_closed_without_shell(monkeypatch):
    call_shell = Mock()
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: False)

    assert not desktop_notification.show_live_mic_error_notification(
        "live-mic-error:session-2",
        "transient_network",
    )
    call_shell.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ["target_changed", "target_unavailable", "insertion_unconfirmed", "method_unsupported", "clipboard_changed"],
)
async def test_dictation_insertion_notice_sends_only_the_reason_off_loop(monkeypatch, reason):
    controller = _WebApiRuntimeDiagnosticsMixin()
    controller._loop = asyncio.get_running_loop()
    controller._detached_task_supervisor = AsyncTaskSupervisor(owner="test")
    loop_thread = threading.get_ident()
    calls = []

    def call_shell(command, payload, *, timeout_seconds):
        calls.append((threading.get_ident(), command, payload, timeout_seconds))
        return {"success": True, "payload": {"accepted": True}}

    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)

    assert controller._notify_dictation_insertion_skipped(reason) is None
    assert not calls
    assert await controller._wait_for_detached_tasks() == 0
    # A worker can report the same reason for a later dictation.
    await asyncio.to_thread(controller._notify_dictation_insertion_skipped, reason)
    assert await controller._wait_for_detached_tasks() == 0
    controller._detached_task_supervisor.seal()
    controller._notify_dictation_insertion_skipped(reason)
    assert await controller._wait_for_detached_tasks() == 0
    assert len(calls) == 2
    for thread, command, payload, timeout in calls:
        assert thread != loop_thread
        assert command == "dictationInsertionSkippedNotify"
        assert payload == {"reason": reason}
        assert 0.05 <= timeout <= 0.6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [None, 42, [], {}, "", "unknown", "TARGET_CHANGED", " target_changed", "target_changed\nPRIVATE_TEXT"],
)
async def test_dictation_insertion_notice_rejects_noncanonical_reasons_before_dispatch(monkeypatch, reason):
    controller = _WebApiRuntimeDiagnosticsMixin()
    controller._spawn_detached_threadsafe = Mock()
    call_shell = Mock()
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)

    controller._notify_dictation_insertion_skipped(reason)
    controller._spawn_detached_threadsafe.assert_not_called()
    assert not await desktop_notification.request_dictation_insertion_skipped_notification(reason)
    call_shell.assert_not_called()


@pytest.mark.asyncio
async def test_dictation_insertion_notice_is_optional_and_does_not_log_error_text(monkeypatch):
    request = desktop_notification.request_dictation_insertion_skipped_notification
    call_shell = Mock(return_value={"success": True, "payload": {"accepted": False, "delivery": "inApp"}})
    log = Mock()
    monkeypatch.setattr(desktop_notification, "logger", log)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: False)
    assert not await request("target_changed")
    call_shell.assert_not_called()

    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    assert not await request("target_changed")
    call_shell.return_value = {"success": True, "payload": {"accepted": True}}
    assert await request("target_changed")
    call_shell.return_value = {"success": False, "payload": {"accepted": True}}
    assert not await request("target_changed")
    call_shell.side_effect = TimeoutError("PRIVATE_TEXT")
    assert not await request("target_changed")
    assert "PRIVATE_TEXT" not in repr(log.mock_calls)


@pytest.mark.asyncio
async def test_dictation_insertion_notice_expires_while_queued(monkeypatch):
    call_shell = Mock()
    monkeypatch.setattr(desktop_notification, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(desktop_notification, "call_shell_ipc", call_shell)
    monkeypatch.setattr(desktop_notification, "time", SimpleNamespace(monotonic=Mock(side_effect=[1.0, 1.8])))

    assert not await desktop_notification.request_dictation_insertion_skipped_notification("target_unavailable")
    call_shell.assert_not_called()
