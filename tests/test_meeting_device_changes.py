"""DeviceMonitor to recording Meeting handoff without sound hardware or native IPC."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import device_monitor, web_api
from src.web_api_meeting_helpers import _MeetingCaptureOwnership


@pytest.fixture
def meeting_devices(monkeypatch):
    meeting = {
        "id": "meeting",
        "state": "recording",
        "captureMetadata": {"captureId": "capture", "deviceSelection": {"microphoneMode": "default"}},
    }
    ctl = object.__new__(web_api.ScriberWebController)
    ctl._meeting_store = SimpleNamespace(active=lambda: meeting)
    ctl._meeting_recorders = {meeting["id"]: object()}
    ctl._persistent_audio_claim = SimpleNamespace(owner_kind="meeting", owner_id=meeting["id"])
    ctl._meeting_capture_ownerships = {
        meeting["id"]: _MeetingCaptureOwnership(
            failure_state="interrupted", meeting_id=meeting["id"], capture_id="capture", native_capture_started=True
        )
    }
    ctl._shutting_down = ctl._is_listening = ctl._is_stopping = False
    ctl._device_monitor = device_monitor.DeviceMonitor()
    ctl._device_monitor.on_devices_changed(ctl._on_devices_changed)
    ctl._device_change_task = None
    ctl._pending_device_change = None
    ctl._device_monitor_startup_ready = asyncio.Event()
    ctl._sync_idle_mic_prewarm_after_settings = AsyncMock()
    ctl._reconnect_meeting_after_device_change = AsyncMock()
    ctl.resolve_microphone_state = lambda _devices: {}
    ctl.broadcast = AsyncMock()
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "")
    return ctl, meeting


async def _drain(ctl):
    await asyncio.sleep(0)  # Run the monitor's call_soon_threadsafe callbacks.
    await asyncio.wait_for(ctl._device_change_task, timeout=2.0)


def _notify(ctl, reason, device_id):
    ctl._device_monitor._last_devices_changed_reason = reason
    ctl._on_devices_changed([{"deviceId": device_id}])


@pytest.mark.asyncio
async def test_default_change_survives_newer_inventory_in_event_loop(meeting_devices, monkeypatch):
    ctl, meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    snapshots = iter([[{"deviceId": "first"}], [{"deviceId": "newest"}]])
    monkeypatch.setattr(device_monitor, "_enumerate_microphones", lambda **_kwargs: next(snapshots))
    for reason in ("native_default_device_changed", "device_added"):
        ctl._device_monitor._refresh_devices(trigger=reason, force=False, refresh_portaudio=False)
    await _drain(ctl)

    ctl.broadcast.assert_awaited_once()
    assert ctl.broadcast.await_args.args[0]["devices"] == [{"deviceId": "newest"}]
    ctl._reconnect_meeting_after_device_change.assert_awaited_once_with(
        meeting, reason="default-device-changed", auto_resume=True
    )


@pytest.mark.asyncio
async def test_default_change_coalesces_with_startup_but_is_consumed_once(meeting_devices):
    ctl, meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    _notify(ctl, "startup", "first")
    _notify(ctl, "default_device_changed", "new")
    _notify(ctl, "native_default_device_changed_stream_idle", "latest")
    assert not ctl._device_monitor_startup_ready.is_set()
    await _drain(ctl)
    assert ctl._device_monitor_startup_ready.is_set()
    _notify(ctl, "poll", "still-latest")
    await _drain(ctl)
    assert ctl.broadcast.await_count == 2
    ctl._reconnect_meeting_after_device_change.assert_awaited_once_with(
        meeting, reason="default-device-changed", auto_resume=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("default_changed", [False, True])
async def test_passive_poll_cannot_complete_a_deferred_startup_refresh(meeting_devices, monkeypatch, default_changed):
    ctl, _meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    monitor = ctl._device_monitor
    refreshes = iter([(False, True), (True, False)])
    monkeypatch.setattr(device_monitor, "get_active_stream_count", lambda: 0)
    monkeypatch.setattr(device_monitor, "_refresh_portaudio_cache", lambda: next(refreshes))
    monkeypatch.setattr(device_monitor, "_enumerate_microphones", lambda **_kwargs: [{"deviceId": "current"}])

    monitor._refresh_devices(trigger="startup", force=True)
    if default_changed:
        monitor.request_native_refresh({"eventKind": "default_device_changed", "flow": "capture"})
    monitor._refresh_devices(trigger="poll", force=False, refresh_portaudio=False)
    await _drain(ctl)
    assert not ctl._device_monitor_startup_ready.is_set()
    trigger = monitor._take_deferred_refresh_trigger_if_idle()
    monitor._refresh_devices(trigger=trigger, force=False)
    await asyncio.sleep(0)
    if ctl._device_change_task:
        await ctl._device_change_task
    assert ctl._device_monitor_startup_ready.is_set()
    assert ctl._reconnect_meeting_after_device_change.await_count == int(default_changed)


@pytest.mark.asyncio
async def test_device_event_during_reconnect_does_not_replay_default_or_lose_startup_completion(meeting_devices):
    ctl, _meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()

    async def reconnect(*_args, **_kwargs):
        if ctl._reconnect_meeting_after_device_change.await_count == 1:
            _notify(ctl, "device_added", "arrived-during-reconnect")
            await asyncio.sleep(0)

    ctl._reconnect_meeting_after_device_change.side_effect = reconnect
    _notify(ctl, "startup", "first")
    _notify(ctl, "default_device_changed", "new")
    await _drain(ctl)
    assert ctl._device_monitor_startup_ready.is_set()
    assert ctl.broadcast.await_count == 2
    ctl._reconnect_meeting_after_device_change.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selection", "latest", "pause"),
    [
        ({"microphoneMode": "explicit", "microphoneDeviceId": "pinned"}, "pinned", False),
        ({"microphoneMode": "explicit", "microphoneDeviceId": "pinned"}, "other", True),
        ({"microphoneMode": "explicit", "microphoneNativeEndpointIdHash": "pin"}, "other", False),
    ],
)
async def test_explicit_input_depends_on_newest_inventory_only(meeting_devices, selection, latest, pause):
    ctl, meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    meeting["captureMetadata"]["deviceSelection"] = selection
    _notify(ctl, "device_removed", "unrelated")
    _notify(ctl, "default_device_changed", latest)
    await _drain(ctl)
    if pause:
        ctl._reconnect_meeting_after_device_change.assert_awaited_once_with(
            meeting, reason="selected-device-removed", auto_resume=False
        )
    else:
        ctl._reconnect_meeting_after_device_change.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["native_not_default_device_changed", "device_added", "poll"])
async def test_unrelated_or_lookalike_reason_does_not_restart_default_capture(meeting_devices, reason):
    ctl, _meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    _notify(ctl, reason, "new")
    await _drain(ctl)
    ctl._reconnect_meeting_after_device_change.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["explicit", "default"])
async def test_restore_during_broadcast_keeps_latest_inventory_and_default_change(meeting_devices, mode):
    ctl, meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    meeting["captureMetadata"]["deviceSelection"] = {"microphoneMode": mode, "microphoneDeviceId": "pinned"}
    snapshots = []
    reconnects = []

    async def publish(payload):
        snapshots.append(payload["devices"][0]["deviceId"])
        if len(snapshots) == 1:
            _notify(ctl, "device_added", "pinned")
            await asyncio.sleep(0)

    async def reconnect(*_args, **_kwargs):
        reconnects.append((snapshots.copy(), web_api._audio_admission_lock(ctl).locked()))

    ctl.broadcast.side_effect = publish
    ctl._reconnect_meeting_after_device_change.side_effect = reconnect
    _notify(ctl, "native_default_device_changed", "removed")
    await _drain(ctl)
    assert snapshots == ["removed", "pinned"]
    if mode == "default":
        assert reconnects == [(["removed", "pinned"], True)]
        ctl._reconnect_meeting_after_device_change.assert_awaited_once_with(
            meeting, reason="default-device-changed", auto_resume=True
        )
    else:
        ctl._reconnect_meeting_after_device_change.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new_capture", "new_meeting", "paused", "shutdown"])
async def test_old_default_event_cannot_restart_a_replacement_or_inactive_meeting(meeting_devices, change):
    ctl, meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    _notify(ctl, "default_device_changed", "old")
    if change == "new_capture":
        ctl._meeting_capture_ownerships["meeting"].capture_id = "replacement"
        meeting["captureMetadata"]["captureId"] = "replacement"
    elif change == "new_meeting":
        meeting["id"] = ctl._persistent_audio_claim.owner_id = "next"
        ctl._meeting_capture_ownerships["next"] = _MeetingCaptureOwnership(
            failure_state="interrupted", meeting_id="next", capture_id="capture", native_capture_started=True
        )
    elif change == "paused":
        meeting["state"] = "paused"
    else:
        ctl._shutting_down = True
        await asyncio.sleep(0)
        assert ctl._device_change_task is None
        ctl.broadcast.assert_not_awaited()
        return
    await _drain(ctl)
    ctl.broadcast.assert_awaited_once()
    ctl._reconnect_meeting_after_device_change.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_default_hint_does_not_restart_a_newer_capture(meeting_devices, monkeypatch):
    ctl, meeting = meeting_devices
    ctl._loop = asyncio.get_running_loop()
    monitor = ctl._device_monitor
    monkeypatch.setattr(device_monitor, "_enumerate_microphones", lambda **_kwargs: [{"deviceId": "new-default"}])
    monitor.request_native_refresh(
        {"eventKind": "default_device_changed", "flow": "capture", "forcePortAudioRefresh": False}
    )
    owner = ctl._meeting_capture_ownerships[meeting["id"]]
    monkeypatch.setattr(
        web_api, "call_shell_ipc", lambda *_args, **_kwargs: {"success": True, "payload": {"captureId": "resumed"}}
    )
    async with owner.setup_lock:
        await owner.request_native_capture("audioMeetingResume", {"meetingId": meeting["id"]})
    meeting["captureMetadata"]["captureId"] = "resumed"
    reason, refresh = monitor._take_due_refresh(float("inf"))
    monitor._refresh_devices(trigger=reason, force=False, refresh_portaudio=refresh)
    await _drain(ctl)

    ctl.broadcast.assert_awaited_once()
    ctl._reconnect_meeting_after_device_change.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("controller_database", "offline_audio_inventory")
@pytest.mark.parametrize(("pinned", "resumed_id"), [(True, ""), (False, "replacement"), (False, "original")])
async def test_coalesced_hotplug_settles_recording_and_durable_gap(monkeypatch, tmp_path, pinned, resumed_id):
    from test_meeting_api import _audio_race_controller, _valid_meeting_native_payload

    from src.api.meeting_capture_routes import MeetingStartCommand

    commands = []

    def shell_call(command, payload, **_kwargs):
        if not command.startswith("audioMeeting"):
            return {"success": False}
        commands.append((command, payload.get("captureId")))
        if command == "audioMeetingStart":
            return {"success": True, "payload": _valid_meeting_native_payload("original")}
        if command == "audioMeetingStop":
            if not pinned and len(commands) == 2:
                # This callback still belongs to the retiring producer, even
                # when the resume command happens to reuse its native id.
                _notify(ctl, "default_device_changed", "late")
            return {"success": True, "payload": {"stopped": True}}
        if command == "audioMeetingResume":
            return {"success": True, "payload": _valid_meeting_native_payload(resumed_id)}
        raise AssertionError(command)

    monkeypatch.setattr(web_api, "call_shell_ipc", shell_call)
    monkeypatch.setattr(web_api, "invalidate_mic_device_resolution_cache", lambda: None)
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "")
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "default")
    monkeypatch.setattr(device_monitor, "_refresh_portaudio_cache", lambda: (True, False))
    snapshots = iter([[{"deviceId": "intermediate"}], [{"deviceId": "replacement"}]])
    monkeypatch.setattr(device_monitor, "_enumerate_microphones", lambda **_kwargs: next(snapshots))
    ctl, _ = _audio_race_controller(monkeypatch, tmp_path)
    ctl._sync_idle_mic_prewarm_after_settings = AsyncMock()
    monitor = ctl._device_monitor
    monitor.on_devices_changed(ctl._on_devices_changed)
    try:
        started = await ctl.start_meeting_capture(
            MeetingStartCommand.parse(
                {
                    "title": "Synthetic input change",
                    "calendarEventId": None,
                    "transcriptionMode": "final_only",
                    "microphoneDeviceId": "pinned" if pinned else "",
                }
            )
        )
        assert started.status == 201
        meeting_id = started.payload["id"]
        monitor.request_refresh()
        monitor.request_native_refresh({"eventKind": "default_device_changed", "flow": "capture"})
        reason, refresh = monitor._take_due_refresh(float("inf"))
        monitor._refresh_devices(trigger=reason, force=False, refresh_portaudio=refresh)
        monitor._refresh_devices(trigger="device_removed", force=False, refresh_portaudio=False)
        await _drain(ctl)

        saved = ctl._meeting_store.get(meeting_id)
        gaps = ctl._meeting_store.audio_gaps(meeting_id)
        assert commands[:2] == [("audioMeetingStart", None), ("audioMeetingStop", "original")]
        if pinned:
            assert commands[2:] == []
            assert saved["state"] == "paused"
            assert saved["errorCode"] == "meeting_device_changed"
            assert gaps == []
        else:
            assert commands[2:] == [("audioMeetingResume", None)]
            assert saved["state"] == "recording"
            assert saved["captureMetadata"]["captureId"] == resumed_id
            assert [gap["reason"] for gap in gaps] == ["default-device-reconnect"]
            assert saved["captureMetadata"]["timelineOffsetMs"] == gaps[0]["endedAtMs"]
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        ctl.shutdown()
        ctl.close_persistence_stores()
