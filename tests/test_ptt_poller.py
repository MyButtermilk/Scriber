"""Exercise the optional Python poller without native key or window access."""

import asyncio
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import pytest_asyncio

from src import web_api_live_mic_control as control
from src.api.live_mic_routes import PushToTalkCommand
from src.runtime.dictation_target import DictationTarget

pytestmark = pytest.mark.asyncio


class _Poller(control._WebApiLiveMicControlMixin):
    """Keep the real registration, ownership checks and background stop scheduler."""

    def __init__(self):
        self._loop = asyncio.get_running_loop()
        self._ptt_task = self._toggle_hotkey_poll_task = self._background_stop_task = None
        self._pending_live_mic_start = self._pending_live_mic_native_cleanup = None
        self._live_mic_start_in_progress_generation = self._live_mic_cancel_start_generation = None
        self._session_id = self._pipeline = self._provider_replay_execution = None
        self._is_listening = self._is_stopping = self._shutting_down = False
        self._push_to_talk_owner = None
        self._push_to_talk_revision = self._last_ptt_error_log = 0
        self._mark_hot_path = Mock()
        self._bind_dictation_stop = Mock()
        self._schedule_state_snapshot_broadcast = Mock()
        self.starts = []
        self.stops = []
        self.sampled = asyncio.Event()
        self.down = "ctrl+f8"

    def is_pressed(self, hotkey):
        self.sampled.set()
        return hotkey == self.down

    async def sample(self):
        self.sampled.clear()
        if self._ptt_task is None:
            self.register_hotkeys()
        await asyncio.wait_for(self.sampled.wait(), timeout=2)

    async def start_listening(self, *, dictation_target, push_to_talk=None):
        if self._is_stopping:
            self._queue_live_mic_start(push_to_talk=push_to_talk, dictation_target=dictation_target)
        elif not self._is_listening:
            self.starts.append(dictation_target)
            self._is_listening = True
            self._session_id = "poller"

    async def stop_listening(self, *, expected_session_id=None):
        self.stops.append(expected_session_id)
        self._is_listening = False
        self._session_id = None

    async def cancel(self):
        self._ptt_task.cancel()
        await asyncio.wait_for(asyncio.gather(self._ptt_task, return_exceptions=True), timeout=2)
        if self._background_stop_task is not None:
            await asyncio.wait_for(asyncio.shield(self._background_stop_task), timeout=2)


@pytest_asyncio.fixture
async def poller(monkeypatch):
    ctl = _Poller()
    ctl.config = SimpleNamespace(MODE="push_to_talk", HOTKEY=ctl.down)
    runtime = SimpleNamespace(
        Config=ctl.config,
        os=SimpleNamespace(getenv=lambda name, default: default),
        _DISABLE_HOTKEYS_ENV="disabled",
        _RUNTIME_MODE_ENV="mode",
        logger=Mock(),
        time=time,
    )
    keyboard = SimpleNamespace(is_pressed=ctl.is_pressed, add_hotkey=Mock(), clear_all_hotkeys=Mock())
    monkeypatch.setitem(sys.modules, "keyboard", keyboard)
    monkeypatch.setattr(control, "_wa", lambda: runtime)
    ctl.capture = Mock(return_value=DictationTarget(123, 123456, 789))
    monkeypatch.setattr(control, "capture_dictation_target", ctl.capture)
    try:
        yield ctl
    finally:
        if ctl._ptt_task is not None:
            await ctl.cancel()
        runtime.logger.warning.assert_not_called()
        runtime.logger.error.assert_not_called()


async def test_rebinding_while_pressed_stops_only_the_owned_session_without_a_new_target(poller):
    await poller.sample()
    assert poller._is_listening
    original = poller._ptt_task
    poller.config.HOTKEY = "ctrl+f9"
    poller.register_hotkeys()
    assert poller._ptt_task is not original
    await asyncio.wait_for(asyncio.gather(original, return_exceptions=True), timeout=2)
    await poller.sample()
    assert not poller._is_listening
    assert poller.stops == ["poller"]
    poller._bind_dictation_stop.assert_called_once_with(None)
    poller.capture.assert_called_once_with()


async def test_unchanged_binding_keeps_held_press_until_physical_release(poller):
    await poller.sample()
    original = poller._ptt_task
    poller.register_hotkeys()
    assert poller._ptt_task is original
    assert poller.stops == []
    poller.down = None
    await poller.sample()
    await poller.sample()
    assert poller.stops == ["poller"]
    poller._bind_dictation_stop.assert_called_once_with(poller.capture.return_value)
    assert poller.capture.call_count == 2


@pytest.mark.parametrize("other", ["active", "replacement", "native", "changed_session"])
@pytest.mark.parametrize("cancel", [True, False])
async def test_poller_cannot_stop_another_recording(poller, other, cancel):
    if other != "active":
        await poller.sample()
        assert poller._is_listening
    poller._is_listening = True
    poller._session_id = "other"
    if other != "changed_session":
        poller._push_to_talk_owner = PushToTalkCommand("native", 99) if other == "native" else None
    await poller.sample()
    if not cancel:
        poller.down = None
        await poller.sample()
    await poller.cancel()
    assert poller._is_listening and poller._session_id == "other"
    assert poller.stops == []
    poller._bind_dictation_stop.assert_not_called()


async def test_cancelled_poller_revokes_its_queued_start(poller):
    poller._is_stopping = True
    await poller.sample()
    assert poller._pending_live_mic_start is not None
    await poller.cancel()
    assert poller._pending_live_mic_start is None
    assert poller.stops == []


async def test_cancelled_poller_preserves_a_queued_button_start(poller):
    poller._is_stopping = True
    await poller.sample()
    poller._queue_live_mic_start()
    button_start = poller._pending_live_mic_start
    assert button_start is not None and button_start.push_to_talk is None
    await poller.cancel()
    assert poller._pending_live_mic_start is button_start
    assert poller.stops == []


async def test_cancellation_after_session_publication_before_start_returns(poller):
    start = poller.start_listening
    published = asyncio.Event()

    async def delayed_start(**kwargs):
        await start(**kwargs)
        published.set()
        await asyncio.Event().wait()

    poller.start_listening = delayed_start
    await poller.sample()
    await asyncio.wait_for(published.wait(), timeout=2)
    await poller.cancel()
    assert poller.stops == ["poller"]
    poller._bind_dictation_stop.assert_called_once_with(None)
    assert poller._push_to_talk_owner is None


async def test_rebind_during_physical_release_leaves_the_original_finalizer_running(poller):
    stop = poller.stop_listening
    finalizing = asyncio.Event()
    finish = asyncio.Event()

    async def delayed_stop(**kwargs):
        finalizing.set()
        await finish.wait()
        await stop(**kwargs)

    poller.stop_listening = delayed_stop
    await poller.sample()
    poller.down = None
    await asyncio.wait_for(finalizing.wait(), timeout=2)
    original = poller._ptt_task
    finalizer = poller._background_stop_task
    try:
        poller.config.HOTKEY = "ctrl+f9"
        poller.register_hotkeys()
        assert poller._ptt_task is not original
        await asyncio.wait_for(asyncio.gather(original, return_exceptions=True), timeout=2)
        assert not finalizer.done()
        poller._bind_dictation_stop.assert_called_once_with(poller.capture.return_value)
    finally:
        finish.set()
    await asyncio.wait_for(asyncio.shield(finalizer), timeout=2)
    assert poller.stops == ["poller"]
