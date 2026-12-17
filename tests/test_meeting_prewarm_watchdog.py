"""Meeting ownership during idle microphone checks and Meeting detection."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src import web_api


@pytest.fixture
def meeting_watchdog(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True)
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "default")
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "")
    shell = Mock(return_value={"success": True, "payload": {"prewarmId": "idle", "stopped": True}})
    manager = web_api.RustAudioPrewarmManager(shell_call=shell)
    monkeypatch.setattr(manager, "_device_selection_payload", lambda *_args, **_kwargs: {})
    assert manager.start_if_enabled()
    shell.reset_mock()

    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._mic_prewarm = manager
    controller._is_listening = controller._is_stopping = False
    controller._mic_watchdog_callback_gap_seconds = 15.0
    controller._log_mic_watchdog_warning = Mock()
    controller._persistent_audio_claim = web_api.AudioAdmissionClaim(
        owner_kind="meeting",
        owner_id="meeting-a",
        controller_id="test-controller",
        state_version=1,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    ownership = web_api._MeetingCaptureOwnership(
        meeting_id="meeting-a", failure_state="interrupted", native_capture_started=True, resume_prewarm=True
    )
    controller._meeting_capture_ownerships = {ownership.meeting_id: ownership}
    return controller, manager, shell


@pytest.mark.asyncio
async def test_device_test_rejects_unconfirmed_mic_release_before_opening_meeting_audio(meeting_watchdog, monkeypatch):
    controller, manager, shell = meeting_watchdog
    controller._mic_post_recording_prewarm_handle = None
    controller._meeting_device_test_active = False
    controller._persistent_audio_claim = None
    controller._meeting_capture_ownerships.clear()
    controller._resume_idle_mic_prewarm_after_capture = Mock()
    shell.return_value = {"success": True, "payload": {"stopped": False}}
    native = Mock()

    def release_audio(*_args):
        assert controller._meeting_device_test_active
        controller._resume_idle_mic_prewarm_after_capture.assert_not_called()

    release = AsyncMock(side_effect=release_audio)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(web_api, "call_shell_ipc", native)
    monkeypatch.setattr(web_api, "_active_meeting_audio_conflict", AsyncMock(return_value=None))
    monkeypatch.setattr(web_api, "_claim_persistent_audio", AsyncMock())
    monkeypatch.setattr(web_api, "_release_persistent_audio", release)

    outcome = await controller.run_meeting_device_test(Mock())
    assert outcome.status == 503
    assert "microphone" in outcome.payload["message"]
    native.assert_not_called()
    assert not controller._meeting_device_test_active
    assert manager.diagnostic_snapshot()["stopPending"]
    release.assert_awaited_once()
    controller._resume_idle_mic_prewarm_after_capture.assert_called_once()
    shell.return_value = {"success": True, "payload": {"stopped": True, "prewarmId": "new-idle"}}
    assert manager.ensure_healthy()
    assert [call.args[0] for call in shell.call_args_list] == [
        "audioPrewarmStop",
        "audioPrewarmStop",
        "audioPrewarmStart",
    ]


@pytest.mark.asyncio
async def test_meeting_skips_idle_health_checks_and_snapshots_until_prewarm_resumes(meeting_watchdog):
    controller, manager, shell = meeting_watchdog
    manager.pause_for_active_capture()
    shell.reset_mock()
    with (
        patch.object(manager, "ensure_healthy", wraps=manager.ensure_healthy) as check,
        patch.object(manager, "diagnostic_snapshot", wraps=manager.diagnostic_snapshot) as snapshot,
    ):
        await controller._run_mic_watchdog_check()
        # A paused Meeting still holds native-audio admission until Stop.
        controller._meeting_capture_ownerships["meeting-a"].native_capture_started = False
        await controller._run_mic_watchdog_check()
        check.assert_not_called()
        snapshot.assert_not_called()
    shell.assert_not_called()
    controller._log_mic_watchdog_warning.assert_not_called()

    controller._persistent_audio_claim = None
    controller._meeting_capture_ownerships.clear()
    assert manager.resume_after_active_capture()
    shell.return_value = {"success": True, "payload": {"active": True}}
    await controller._run_mic_watchdog_check()
    assert [call.args[0] for call in shell.call_args_list] == ["audioPrewarmStart", "audioPrewarmStatus"]
    controller._log_mic_watchdog_warning.assert_not_called()


@pytest.mark.asyncio
async def test_meeting_retries_unconfirmed_prewarm_stop_and_warns_only_while_unconfirmed(meeting_watchdog):
    controller, manager, shell = meeting_watchdog
    shell.return_value = {"success": True, "payload": {"stopped": False}}
    manager.pause_for_active_capture()
    await controller._run_mic_watchdog_check()
    controller._log_mic_watchdog_warning.assert_called_once()
    assert controller._log_mic_watchdog_warning.call_args.kwargs["diagnostics"]["stopPending"] is True
    shell.return_value = {"success": True, "payload": {"stopped": True}}
    await controller._run_mic_watchdog_check()
    await controller._run_mic_watchdog_check()
    assert [call.args[0] for call in shell.call_args_list] == ["audioPrewarmStop"] * 3
    assert all(call.args[1]["prewarmId"] == "idle" for call in shell.call_args_list)
    assert not manager.is_active
    controller._log_mic_watchdog_warning.assert_called_once()


@pytest.mark.asyncio
async def test_meeting_pause_during_idle_status_ignores_stale_failure(meeting_watchdog):
    controller, manager, shell = meeting_watchdog

    def reply(command, *_args, **_kwargs):
        if command == "audioPrewarmStatus":
            manager.pause_for_active_capture()
            return {"success": True, "payload": {"active": False}}
        return {"success": True, "payload": {"stopped": True}}

    shell.side_effect = reply
    await controller._run_mic_watchdog_check()
    assert [call.args[0] for call in shell.call_args_list] == ["audioPrewarmStatus", "audioPrewarmStop"]
    controller._log_mic_watchdog_warning.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["released", "different_meeting", "lost", "cleaned_up"])
async def test_orphaned_pause_does_not_hide_idle_watchdog_failure(meeting_watchdog, change):
    controller, manager, _shell = meeting_watchdog
    manager.pause_for_active_capture()
    if change == "released":
        controller._persistent_audio_claim = None
    elif change == "different_meeting":
        controller._persistent_audio_claim = replace(controller._persistent_audio_claim, owner_id="meeting-b")
    elif change == "lost":
        controller._meeting_capture_ownerships["meeting-a"].loss_requested = True
    else:
        controller._meeting_capture_ownerships["meeting-a"].cleanup_complete = True
    await controller._run_mic_watchdog_check()
    controller._log_mic_watchdog_warning.assert_called_once()


@pytest.mark.asyncio
async def test_failed_idle_resume_clears_pause_and_still_reports_real_start_failure(meeting_watchdog):
    controller, manager, shell = meeting_watchdog
    manager.pause_for_active_capture()
    controller._persistent_audio_claim = None
    shell.return_value = {"success": False, "errorCode": "unavailable"}
    assert not manager.resume_after_active_capture()
    assert manager.diagnostic_snapshot()["pausedForActiveCapture"] is False
    await controller._run_mic_watchdog_check()
    assert [call.args[0] for call in shell.call_args_list] == [
        "audioPrewarmStop",
        "audioPrewarmStart",
        "audioPrewarmStart",
    ]
    controller._log_mic_watchdog_warning.assert_called_once()


@pytest.mark.asyncio
async def test_live_mic_pipeline_still_reports_failure_after_switch_from_meeting(meeting_watchdog):
    controller, manager, shell = meeting_watchdog
    manager.pause_for_active_capture()
    controller._persistent_audio_claim = replace(controller._persistent_audio_claim, owner_kind="live_mic")
    controller._is_listening = True
    controller._pipeline = Mock()
    controller._pipeline.ensure_audio_health.return_value = False
    controller._pipeline.audio_diagnostics.return_value = {"streamActive": False}
    shell.reset_mock()
    await controller._run_mic_watchdog_check()
    controller._pipeline.ensure_audio_health.assert_called_once_with(reason="watchdog", max_callback_gap_seconds=15.0)
    controller._log_mic_watchdog_warning.assert_called_once_with(
        "Live microphone watchdog could not verify active capture", diagnostics={"streamActive": False}
    )
    shell.assert_not_called()


@pytest.fixture
def meeting_detection(meeting_watchdog, monkeypatch):
    controller, _manager, _shell = meeting_watchdog
    controller._clients = {object(): "legacy"}
    controller._shutting_down = False
    controller._meeting_detection = {"detectionId": "previous"}
    controller._dismissed_meeting_detections = set()
    controller._meeting_store = Mock()
    controller._meeting_store.active.return_value = None
    controller._outlook_calendar = Mock()
    controller._outlook_calendar.current_event.return_value = None
    controller.broadcast = AsyncMock()
    probe = Mock(return_value={"success": True, "payload": {"detected": True, "label": "Call", "windowHash": "1"}})
    monkeypatch.setattr(web_api, "call_shell_ipc", probe)
    return controller, probe


@pytest.mark.asyncio
@pytest.mark.parametrize("release", ["stop", "loss"])
async def test_detection_skips_local_recording_and_pause_then_rechecks_database(
    meeting_detection, monkeypatch, release
):
    controller, probe = meeting_detection
    owner = controller._meeting_capture_ownerships["meeting-a"]
    active = controller._meeting_store.active
    polls = []

    async def tick(seconds):
        assert seconds == 10.0
        polls.append((active.call_count, probe.call_count, controller._meeting_detection is not None))
        if len(polls) == 1:
            owner.native_capture_started = False  # Pause still retains the Meeting.
        elif len(polls) == 2:
            if release == "stop":
                controller._persistent_audio_claim = None
                controller._meeting_capture_ownerships.clear()
            else:
                owner.loss_requested = True
            active.return_value = {"id": "other", "state": "finalizing"}
        elif len(polls) == 3:
            active.return_value = None
        else:
            controller._shutting_down = True

    monkeypatch.setattr(web_api.asyncio, "sleep", tick)
    await controller._meeting_detection_loop()
    assert polls == [(0, 0, False), (0, 0, False), (1, 0, False), (2, 1, True)]
    probe.assert_called_once_with("meetingDetectionStatus", {}, timeout_seconds=1.5)
    controller.broadcast.assert_awaited_once()
    assert controller.broadcast.await_args.args[0]["type"] == "meeting_detected"


@pytest.mark.asyncio
async def test_detection_discards_probe_if_local_meeting_starts_during_ipc(meeting_detection, monkeypatch):
    controller, probe = meeting_detection
    claim = controller._persistent_audio_claim
    controller._persistent_audio_claim = None

    async def start_while_waiting(call, *args, **kwargs):
        result = call(*args, **kwargs)
        controller._persistent_audio_claim = claim
        return result

    async def finish_poll(seconds):
        assert seconds == 10.0
        controller._shutting_down = True

    monkeypatch.setattr(web_api.asyncio, "to_thread", start_while_waiting)
    monkeypatch.setattr(web_api.asyncio, "sleep", finish_poll)
    await controller._meeting_detection_loop()
    controller._meeting_store.active.assert_called_once()
    probe.assert_called_once()
    controller.broadcast.assert_not_awaited()
    controller._outlook_calendar.current_event.assert_not_called()
    assert controller._meeting_detection is None


@pytest.mark.asyncio
async def test_detection_wakes_for_reconnected_client_after_failed_meeting_cleanup(meeting_detection, monkeypatch):
    controller, probe = meeting_detection
    controller._clients.clear()
    controller._client_send_locks = {}
    controller._meeting_detection_wake = asyncio.Event()

    async def reconnect(wake, *, timeout):
        assert timeout == 60.0
        controller._meeting_store.active.assert_not_called()
        probe.assert_not_called()
        controller._meeting_capture_ownerships["meeting-a"].cleanup_complete = True
        await controller.add_client(object())
        assert controller._meeting_detection_wake.is_set()
        await wake

    async def finish_poll(seconds):
        assert seconds == 10.0
        controller._shutting_down = True

    monkeypatch.setattr(web_api.asyncio, "wait_for", reconnect)
    monkeypatch.setattr(web_api.asyncio, "sleep", finish_poll)
    await controller._meeting_detection_loop()
    controller._meeting_store.active.assert_called_once()
    probe.assert_called_once()
    controller.broadcast.assert_awaited_once()


@pytest.mark.asyncio
async def test_detection_queries_outlook_current_event_off_event_loop_thread(meeting_detection, monkeypatch):
    import threading

    controller, probe = meeting_detection
    controller._persistent_audio_claim = None
    controller._meeting_capture_ownerships.clear()
    loop_thread_id = threading.get_ident()
    current_event_threads: list[int] = []

    def tracked_current_event():
        current_event_threads.append(threading.get_ident())
        return {"id": "evt-detect", "subject": "Daily Standup"}

    controller._outlook_calendar.current_event.side_effect = tracked_current_event

    async def finish_poll(seconds):
        assert seconds == 10.0
        controller._shutting_down = True

    monkeypatch.setattr(web_api.asyncio, "sleep", finish_poll)
    await controller._meeting_detection_loop()
    probe.assert_called_once()
    assert len(current_event_threads) == 1
    assert current_event_threads[0] != loop_thread_id
    assert controller._meeting_detection is not None
    assert controller._meeting_detection["calendarEvent"]["id"] == "evt-detect"
