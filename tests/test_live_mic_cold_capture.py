"""Cold Live Mic startup with an in-memory sidecar and a local Pipecat sink."""

import asyncio
import builtins
import contextlib
import importlib
import queue
import sys
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
import pytest_asyncio
from pipecat.frames.frames import InputAudioRawFrame
from pipecat.processors.frame_processor import FrameProcessor

from src import microphone, pipeline, web_api
from src.api.live_mic_routes import LiveMicStartCommand, PushToTalkCommand
from src.config import Config
from src.mic_prewarm import RustAudioPrewarmManager
from src.runtime.audio_frame_pipe import AUDIO_FRAME_FLAG_END_OF_STREAM, AUDIO_FRAME_FLAG_PREBUFFER, AudioFrameHeader


class _Sidecar:
    """Keep the requested number of blocks until promotion, then stream SAF1."""

    def __init__(self):
        self.idle = None
        self.live = False
        self.blocks = queue.Queue()
        self.starts = []
        self.prewarms = []
        self.prewarm_stops = []
        self.stops = []
        self.lease = 0
        self.unconfirmed_stops = 0
        self.unconfirmed_prewarm_stops = 0
        self.last = 0
        self.sequence = 0

    def read(self, size):
        data = self.blocks.get(timeout=15)
        if isinstance(data, threading.Event):
            data.set()
            data = self.blocks.get(timeout=15)
        assert len(data) == size
        return data

    def wait_for_reader(self):
        # The next header read proves the preceding PCM callback completed.
        consumed = threading.Event()
        self.blocks.put(consumed)
        assert consumed.wait(15)

    def _frame(self, marker, flags=0):
        frames = Config.MIC_BLOCK_SIZE if marker else 0
        timestamp = self.sequence * Config.MIC_BLOCK_SIZE * 1_000_000 // Config.SAMPLE_RATE
        self.blocks.put(AudioFrameHeader(2 * frames, self.sequence, timestamp, frames, 1, flags).encode())
        if frames:
            self.blocks.put(marker.to_bytes(2, "little") * frames)
        self.sequence += 1

    def speak(self):
        self.last += 1
        if self.live:
            self._frame(self.last)
        elif self.idle is not None:
            self.idle.append(self.last)

    def _open_idle(self, prebuffer_ms):
        self.lease += 1
        samples = prebuffer_ms * Config.SAMPLE_RATE // 1000
        self.idle = deque(maxlen=(samples + Config.MIC_BLOCK_SIZE - 1) // Config.MIC_BLOCK_SIZE)
        return {"prewarmId": f"idle-{self.lease}"}

    def shell(self, command, payload, **_kwargs):
        if command == "audioPrewarmStart":
            self.prewarms.append(payload["prebufferMs"])
            result = self._open_idle(payload["prebufferMs"])
        elif command == "audioPrewarmStop":
            self.prewarm_stops.append(payload["prewarmId"])
            if self.unconfirmed_prewarm_stops:
                self.unconfirmed_prewarm_stops -= 1
                raise TimeoutError("synthetic lost prewarm stop receipt")
            self.idle = None
            result = {"stopped": True}
        elif command == "audioCaptureStart":
            assert not self.live
            self.starts.append(payload["prewarmId"])
            self.live = True
            self.sequence = 0
            if payload["prewarmId"]:
                assert payload["prewarmId"] == f"idle-{self.lease}"
                for marker in self.idle:
                    self._frame(marker, AUDIO_FRAME_FLAG_PREBUFFER)
                self.idle = None
            self.speak()  # First non-prebuffer block commits adoption.
            result = {
                "streamId": f"capture-{len(self.starts)}",
                "framePipe": "memory",
                "frameProtocol": payload["frameProtocol"],
                "wasapiClientReused": bool(payload["prewarmId"]),
            }
        elif command == "audioCaptureStop":
            self.stops.append(payload)
            if self.live:
                self.live = False
                self._frame(0, AUDIO_FRAME_FLAG_END_OF_STREAM)
            if self.unconfirmed_stops:
                self.unconfirmed_stops -= 1
                raise TimeoutError("synthetic lost stop receipt")
            result = {"stopped": True, "eosWritten": True}
            if payload.get("demoteToPrewarm"):
                result.update(self._open_idle(self.prewarms[-1]), demotedToPrewarm=True)
        else:
            raise AssertionError(command)
        return {"success": True, "payload": result}


@pytest_asyncio.fixture
async def cold_mic(monkeypatch, controller_database, offline_audio_inventory, request):
    sidecar = _Sidecar()
    manager = RustAudioPrewarmManager(shell_call=sidecar.shell)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", lambda: manager)
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "update_overlay_audio", Mock())

    def load_runtime():
        web_api.ScriberPipeline = pipeline.ScriberPipeline
        return web_api.ScriberPipeline

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", load_runtime)
    monkeypatch.setattr(Config, "MIC_DEVICE", "default")
    monkeypatch.setattr(Config, "FAVORITE_MIC", "")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", True)
    prebuffer, block_size = getattr(request, "param", (400, 320))
    monkeypatch.setattr(Config, "MIC_PREBUFFER_MS", prebuffer)
    monkeypatch.setattr(Config, "MIC_BLOCK_SIZE", block_size)
    monkeypatch.setattr(Config, "MIC_AUTO_STOP_ENABLED", False)
    monkeypatch.setattr(Config, "SEGMENT_SPEECH_WITH_VAD", False)
    monkeypatch.delenv("SCRIBER_LIVE_MIC_COLD_START_PREBUFFER_MS", raising=False)
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.delenv("SCRIBER_B7_PROVIDER_REPLAY_RUN_ID", raising=False)
    monkeypatch.setattr(pipeline, "_analyzer_warmup_enabled", lambda: False)
    source = microphone.RustPrototypeFrameSource
    monkeypatch.setattr(
        microphone,
        "RustPrototypeFrameSource",
        lambda **kwargs: source(
            **kwargs, shell_call=sidecar.shell, reader_factory=lambda *_a, **_kw: contextlib.nullcontext(sidecar)
        ),
    )
    ctl = web_api.ScriberWebController(asyncio.get_running_loop())
    for name in (
        "_schedule_live_provider_tls_prewarm",
        "_notify_live_mic_failure_async",
        "_show_initializing_overlay_async",
        "_show_recording_overlay_async",
        "_show_transcribing_overlay_async",
        "_show_error_overlay_async",
        "_hide_recording_overlay_async",
    ):
        monkeypatch.setattr(ctl, name, Mock())
    monkeypatch.setattr(ctl, "_select_available_provider", lambda: "gemini_realtime")
    monkeypatch.setattr(ctl, "_validate_live_provider_ready", lambda _provider: None)
    monkeypatch.setattr(pipeline.ScriberPipeline, "_provider_session", lambda _self: contextlib.nullcontext())
    received = []
    complete = asyncio.Event()

    class Sink(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, InputAudioRawFrame):
                marker = int.from_bytes(frame.audio[:2], "little")
                assert frame.audio == marker.to_bytes(2, "little") * Config.MIC_BLOCK_SIZE
                assert frame.sample_rate == Config.SAMPLE_RATE and frame.num_channels == 1
                received.append(marker)
                if marker == sidecar.last:
                    complete.set()
            await self.push_frame(frame, direction)

    monkeypatch.setattr(pipeline.ScriberPipeline, "_create_stt_service", lambda *_args: Sink())
    try:
        await ctl._mic_prewarm_task
        assert manager.is_active
        yield ctl, sidecar, received, complete
    finally:
        if ctl._is_listening:
            await asyncio.wait_for(ctl.stop_listening(), timeout=15)
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        ctl.shutdown()


def test_native_capture_setup_does_not_import_pipecat(monkeypatch, offline_audio_inventory):
    # Other tests may already have loaded all of Pipecat. Reject even an
    # import-cache hit while loading the native microphone module afresh.
    import src

    original_import = builtins.__import__

    def restricted_import(name, *args, **kwargs):
        if name.split(".", 1)[0] == "pipecat" or name in {"src.pipeline", "src.microphone_transport"}:
            pytest.fail(f"Premature runtime import: {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "src.microphone")
    monkeypatch.delattr(src, "microphone")
    monkeypatch.setattr(builtins, "__import__", restricted_import)
    native = importlib.import_module("src.microphone")
    mic = native.MicrophoneInput()
    assert "transport" not in vars(mic)


@pytest.mark.asyncio
@pytest.mark.parametrize("already_warm", [True, False])
async def test_always_on_cold_start_preserves_pcm_during_runtime_load(monkeypatch, cold_mic, already_warm):
    ctl, sidecar, received, complete = cold_mic
    if already_warm:
        monkeypatch.setattr(
            microphone,
            "_rust_audio_device_selection_payload",
            Mock(side_effect=AssertionError("warm lease repeated device inventory")),
        )
    else:
        ctl._mic_prewarm.stop(reason="test_idle_start_pending")
    monkeypatch.setattr(ctl, "_mic_low_rms_clear_threshold", 0.000001)  # Marker 1 is already audible.
    loop_thread = threading.get_ident()

    def delayed_load():
        if web_api.ScriberPipeline is None:
            assert threading.get_ident() != loop_thread
            claim = web_api._audio_admission_owner(ctl).current
            assert claim is not None
            for _ in range(80):  # Deterministic 1.6 seconds of PCM, without wall-clock sleeps.
                sidecar.speak()
            if sidecar.live:
                sidecar.wait_for_reader()
                assert ctl._hot_path_has_mark(claim.owner_id, "first_audio_frame")
                assert ctl._hot_path_has_mark(claim.owner_id, "first_audible_audio_frame")
                assert not web_api.update_overlay_audio.called
            web_api.ScriberPipeline = pipeline.ScriberPipeline
        return web_api.ScriberPipeline

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", delayed_load)
    loop = asyncio.get_running_loop()
    submit = loop.run_in_executor
    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        # A concurrent import submitted first would starve capture on this pool.
        patch.setattr(loop, "run_in_executor", lambda executor, *args: submit(executor or pool, *args))
        assert await asyncio.wait_for(ctl.start_listening(), timeout=15) is None
        await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == list(range(1, 82))
    if already_warm:
        assert sidecar.prewarms == [400]
        assert sidecar.starts == ["idle-1"]
    else:
        assert sidecar.starts == [""]
    assert ctl._show_recording_overlay_async.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("always_on", [True, False])
@pytest.mark.parametrize("cold_runtime", [True, False])
async def test_start_adopts_an_inflight_idle_start_once(monkeypatch, cold_mic, always_on, cold_runtime):
    ctl, sidecar, received, complete = cold_mic
    manager = ctl._mic_prewarm
    manager.stop(reason="test_restart")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", always_on)
    if not cold_runtime:
        monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    wait = manager._start_settled.wait

    def held_idle_response(command, payload, **kwargs):
        response = sidecar.shell(command, payload, **kwargs)
        if command == "audioPrewarmStart":
            sidecar.speak()
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(15)
        return response

    def release_when_awaited(*args, **kwargs):
        release.set()
        return wait(*args, **kwargs)

    monkeypatch.setattr(manager, "_shell_call", held_idle_response)
    monkeypatch.setattr(manager._start_settled, "wait", release_when_awaited)
    idle = asyncio.create_task(asyncio.to_thread(manager.start_if_enabled, temporary=not always_on))
    try:
        await asyncio.wait_for(entered.wait(), timeout=15)
        assert await ctl.start_listening() is None
        assert release.is_set()
        await asyncio.wait_for(complete.wait(), timeout=15)
    finally:
        release.set()
        await idle
    assert sidecar.starts == ["idle-2"]
    assert sidecar.prewarm_stops == ["idle-1"]
    assert received == [1, 2]


@pytest.mark.asyncio
async def test_cold_start_does_not_replace_an_unconfirmed_stale_lease(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    monkeypatch.setattr(Config, "MIC_BLOCK_SIZE", 160)  # Reject the old lease.
    sidecar.unconfirmed_prewarm_stops = 1
    loader = Mock(side_effect=AssertionError("startup passed an unconfirmed lease"))
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", loader)
    error = await ctl.start_listening()
    assert error.code == "rustAudioCaptureStartFailed" and error.retryable
    assert not sidecar.starts and not received and not loader.called
    assert ctl._persistent_audio_claim is not None
    assert sidecar.prewarm_stops == ["idle-1"]
    assert await ctl.stop_listening() is None
    assert sidecar.prewarm_stops == ["idle-1", "idle-1"]
    assert ctl._persistent_audio_claim is None


@pytest.mark.asyncio
@pytest.mark.parametrize("missed_receipts", [0, 1, 100])
async def test_warm_runtime_waits_for_stale_prewarm_retirement(monkeypatch, cold_mic, missed_receipts):
    ctl, sidecar, received, complete = cold_mic
    monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)
    monkeypatch.setattr(Config, "MIC_BLOCK_SIZE", 160)
    sidecar.unconfirmed_prewarm_stops = missed_receipts
    assert await ctl.start_listening() is None
    task = ctl._pipeline_task
    assert task is not None
    delivered = asyncio.create_task(complete.wait())
    try:
        done, _ = await asyncio.wait([task, delivered], timeout=15, return_when=asyncio.FIRST_COMPLETED)
        assert done and sidecar.prewarm_stops[0] == "idle-1"
        if missed_receipts:
            assert not sidecar.starts and not received
            assert not ctl._show_recording_overlay_async.called
            await ctl._wait_for_detached_tasks()
            assert not ctl._is_listening
            if missed_receipts > 1:
                assert ctl._mic_prewarm.requires_capture_cleanup
                assert ctl._persistent_audio_claim is not None
                assert (await ctl.start_live_mic(LiveMicStartCommand(False, None, False))).status == 400
                assert not sidecar.starts and not received
                sidecar.unconfirmed_prewarm_stops = 0
                assert (await ctl.stop_live_mic()).status == 200
            assert ctl._persistent_audio_claim is None
            assert not ctl._mic_prewarm.requires_capture_cleanup
            assert set(sidecar.prewarm_stops) == {"idle-1"}
        else:
            assert delivered in done and received == [1]
            assert sidecar.starts == [""]
    finally:
        delivered.cancel()
        await asyncio.gather(delivered, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_mic", [(400, 128)], indirect=True)
async def test_smallest_blocks_preserve_a_full_cold_start_window(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    for _ in range(50):  # 400 ms of configured idle audio at 8 ms per block.
        sidecar.speak()
    load = web_api._load_scriber_pipeline_runtime

    def delayed_load():
        if web_api.ScriberPipeline is None:
            for _ in range(750):  # Six seconds after the first live block.
                sidecar.speak()
            sidecar.wait_for_reader()
        return load()

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", delayed_load)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == list(range(1, 802))


@pytest.mark.asyncio
async def test_exhausted_startup_queue_fails_before_provider_activation(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    load = web_api._load_scriber_pipeline_runtime

    def delayed_load():
        if web_api.ScriberPipeline is None:
            for _ in range(512):  # The first live block already occupies a slot.
                sidecar.speak()
            sidecar.wait_for_reader()
        return load()

    constructor = Mock(side_effect=AssertionError("partial audio reached pipeline construction"))
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", delayed_load)
    monkeypatch.setattr(web_api, "_create_scriber_pipeline", constructor)
    error = await ctl.start_listening()
    assert error.code == "rustAudioCaptureStartFailed" and error.retryable
    assert not constructor.called and not received
    assert not sidecar.live and not ctl._show_recording_overlay_async.called
    assert ctl._persistent_audio_claim is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_mic", [(0, 320), (400, 320)], indirect=True)
async def test_cold_start_uses_only_the_configured_idle_window(cold_mic):
    ctl, sidecar, received, complete = cold_mic
    for _ in range(40):
        sidecar.speak()
    assert not sidecar.live and not sidecar.starts and not received
    assert sidecar.prewarms == [Config.MIC_PREBUFFER_MS]
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == list(range(41 - Config.MIC_PREBUFFER_MS // 20, 42))
    await ctl.stop_listening()
    assert not sidecar.live and ctl._persistent_audio_claim is None
    complete.clear()
    received.clear()
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert sidecar.starts == ["idle-1", "idle-2"]
    assert received == [42]


@pytest.mark.asyncio
async def test_manual_start_records_only_after_consent_and_clears_audio_on_stop(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    ctl._mic_prewarm.stop(reason="test_always_on_disabled")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0)
    load = web_api._load_scriber_pipeline_runtime

    def delayed_load():
        if web_api.ScriberPipeline is None:
            assert sidecar.prewarms == [400, 6000]
            assert not sidecar.live and not sidecar.starts and not received
            assert ctl._persistent_audio_claim is not None
            for _ in range(80):
                sidecar.speak()
        return load()

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", delayed_load)
    for _ in range(40):
        sidecar.speak()
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == list(range(41, 122))
    await ctl.stop_listening()
    assert not sidecar.live and sidecar.idle is None
    received.clear()
    complete.clear()
    for _ in range(40):
        sidecar.speak()
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == [162]


@pytest.mark.asyncio
async def test_failed_preflight_leaves_the_authorized_idle_policy_untouched(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    loader = Mock()
    monkeypatch.setattr(ctl, "_validate_live_provider_ready", Mock(side_effect=ValueError("not configured")))
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", loader)
    assert await ctl.start_listening() is not None
    assert not sidecar.starts and not received and not loader.called
    assert sidecar.prewarms == [400] and not sidecar.prewarm_stops
    assert ctl._persistent_audio_claim is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_kind", ["request", "direct", "cancel_pending", "hotkey_cancel_pending", "stale_session", "ignored_release"]
)
async def test_stop_before_admission_only_revokes_earlier_unscoped_starts(cold_mic, stop_kind):
    ctl, sidecar, received, complete = cold_mic
    command = LiveMicStartCommand(False, None, False)
    async with web_api._audio_admission_lock(ctl):
        earlier = asyncio.create_task(ctl.start_live_mic(command), eager_start=True)
        assert not earlier.done() and ctl._live_mic_start_in_progress_generation is None
        if stop_kind == "direct":
            stop = asyncio.create_task(ctl.stop_live_mic(), eager_start=True)
        elif stop_kind == "request":
            result = ctl.request_live_mic_stop()
            assert result.payload["stopAccepted"] and result.payload["alreadyStopped"]
        elif stop_kind in {"cancel_pending", "hotkey_cancel_pending"}:
            ctl._queue_live_mic_start()
            if stop_kind == "cancel_pending":
                assert (await ctl.resolve_live_mic_toggle()).status == 200
            else:
                await ctl._handle_hotkey_toggle()
            assert ctl._pending_live_mic_start is None
        elif stop_kind == "stale_session":
            assert ctl.request_live_mic_stop(expected_session_id="old").status == 409
        else:
            release = ctl.request_live_mic_stop(PushToTalkCommand("previous", 2))
            assert release.payload["pushToTalkIgnored"]
    assert (await asyncio.wait_for(earlier, 15)).status == 200
    if stop_kind == "direct":
        assert (await asyncio.wait_for(stop, 15)).status == 200
    if stop_kind not in {"stale_session", "ignored_release"}:
        assert not sidecar.starts and not received and not ctl._is_listening
        assert ctl._pending_live_mic_start is None and ctl._persistent_audio_claim is None
        assert (await ctl.start_live_mic(command)).status == 200
    await asyncio.wait_for(complete.wait(), 15)
    assert sidecar.starts == ["idle-1"] and received == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["release_then_press", "press_then_release", "both_released", "ui_waiting"])
async def test_gesture_edges_while_admission_is_blocked(cold_mic, order):
    ctl, sidecar, received, complete = cold_mic
    first = LiveMicStartCommand(False, None, False, PushToTalkCommand("A", 1))
    successor = LiveMicStartCommand(False, None, False, None if order == "ui_waiting" else PushToTalkCommand("B", 3))
    release_a = PushToTalkCommand("A", 2)
    async with web_api._audio_admission_lock(ctl):
        press = asyncio.create_task(ctl.start_live_mic(first), eager_start=True)
        if order == "release_then_press":
            assert ctl.request_live_mic_stop(release_a).payload["stopAccepted"]
        second = asyncio.create_task(ctl.start_live_mic(successor), eager_start=True)
        if order != "release_then_press":
            result = ctl.request_live_mic_stop(release_a)
            assert bool(result.payload.get("pushToTalkIgnored")) == (order != "ui_waiting")
        if order == "both_released":
            assert ctl.request_live_mic_stop(PushToTalkCommand("B", 4)).payload["stopAccepted"]
    first_result, _ = await asyncio.wait_for(asyncio.gather(press, second), 15)
    assert first_result.payload["pushToTalkIgnored"]
    if order == "both_released":
        assert not sidecar.starts and not received and not ctl._is_listening
        assert ctl._persistent_audio_claim is None and ctl._push_to_talk_owner is None
    else:
        assert ctl._is_listening and ctl._push_to_talk_owner == successor.push_to_talk
        await asyncio.wait_for(complete.wait(), 15)
        assert sidecar.starts == ["idle-1"] and received == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stop_kind", ["direct", "request", "toggle", "request_twice", "direct_restart", "request_restart", "direct_cancel"]
)
async def test_stop_during_import_also_revokes_an_earlier_duplicate_start(monkeypatch, cold_mic, stop_kind):
    ctl, sidecar, received, complete = cold_mic
    command = LiveMicStartCommand(False, None, False)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    load = web_api._load_scriber_pipeline_runtime
    constructor = Mock(wraps=web_api._create_scriber_pipeline)

    def held_import():
        if web_api.ScriberPipeline is None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(15)
        return load()

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", held_import)
    monkeypatch.setattr(web_api, "_create_scriber_pipeline", constructor)
    first = asyncio.create_task(ctl.start_live_mic(command))
    try:
        await asyncio.wait_for(entered.wait(), 15)
        for _ in range(20):
            sidecar.speak()
        duplicate = asyncio.create_task(ctl.start_live_mic(command), eager_start=True)
        assert not duplicate.done() and sidecar.live and not received
        if stop_kind.startswith("direct"):
            stop = asyncio.create_task(ctl.stop_live_mic(), eager_start=True)
            if stop_kind == "direct_cancel":
                stop.cancel()
        else:
            if stop_kind == "toggle":
                ctl._ignore_toggle_stop_until = 0
                assert (await ctl.resolve_live_mic_toggle()).payload["stopAccepted"]
            else:
                assert ctl.request_live_mic_stop().payload["stopScheduled"]
            stop = ctl._background_stop_task
            if stop_kind == "request_twice":
                third = asyncio.create_task(ctl.start_live_mic(command), eager_start=True)
                assert ctl.request_live_mic_stop().payload["alreadyFinalizing"]
        if stop_kind.endswith("_restart"):
            successor = LiveMicStartCommand(False, None, False, PushToTalkCommand("new", 1))
            restart = asyncio.create_task(ctl.start_live_mic(successor), eager_start=True)
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(first, duplicate), 15)
    if stop_kind == "direct_cancel":
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop, 15)
    else:
        await asyncio.wait_for(stop, 15)
    if stop_kind == "request_twice":
        await asyncio.wait_for(third, 15)
    if stop_kind.endswith("_restart"):
        await asyncio.wait_for(restart, 15)
        assert ctl._push_to_talk_owner == successor.push_to_talk
    else:
        await ctl._wait_for_detached_tasks()
        assert not constructor.called and not received and not sidecar.live
        assert sidecar.starts == ["idle-1"] and ctl._pending_live_mic_start is None
        assert not ctl._is_listening and ctl._persistent_audio_claim is None
        assert (await ctl.start_live_mic(command)).status == 200
    await asyncio.wait_for(complete.wait(), 15)
    assert constructor.call_count == 1
    assert received == [22] and sidecar.starts == ["idle-1", "idle-2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("always_on", [False, True])
@pytest.mark.parametrize("push_to_talk", [False, True])
async def test_stop_retires_capture_before_a_blocked_runtime_import_returns(
    monkeypatch, cold_mic, always_on, push_to_talk
):
    ctl, sidecar, received, _complete = cold_mic
    loop = asyncio.get_running_loop()
    entered, closed = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    load = web_api._load_scriber_pipeline_runtime
    shell = sidecar.shell
    if not always_on:
        ctl._mic_prewarm.stop(reason="test_always_on_disabled")
        monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
        monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0)

    def held_import():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(15)
        return load()

    def native(command, payload, **kwargs):
        response = shell(command, payload, **kwargs)
        if command in {"audioCaptureStop", "audioPrewarmStop"}:
            loop.call_soon_threadsafe(closed.set)
        return response

    monkeypatch.setattr(sidecar, "shell", native)
    monkeypatch.setattr(ctl._mic_prewarm, "_shell_call", native)
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", held_import)
    constructor = Mock(side_effect=AssertionError("Stopped import activated the provider"))
    monkeypatch.setattr(web_api, "_create_scriber_pipeline", constructor)
    press = PushToTalkCommand("gesture", 1) if push_to_talk else None
    submit = loop.run_in_executor
    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as patch:
        # A runtime import sharing the only cleanup worker would prevent
        # native Stop even if the controller had already accepted it.
        patch.setattr(loop, "run_in_executor", lambda executor, *args: submit(executor or pool, *args))
        start = asyncio.create_task(ctl.start_live_mic(LiveMicStartCommand(False, None, False, press)))
        try:
            await asyncio.wait_for(entered.wait(), 15)
            for _ in range(10):
                sidecar.speak()
            stop = ctl.request_live_mic_stop(PushToTalkCommand("gesture", 2) if push_to_talk else None)
            assert stop.payload["stopScheduled"]
            await asyncio.wait_for(closed.wait(), 15)
            assert not start.done() and not sidecar.live and not received
            assert always_on or sidecar.idle is None
        finally:
            release.set()
            await asyncio.wait_for(start, 15)
            if ctl._background_stop_task:
                await asyncio.wait_for(ctl._background_stop_task, 15)
    assert not constructor.called and not received and not ctl._persistent_audio_claim


@pytest.mark.asyncio
async def test_no_capture_if_stop_arrives_before_audio_admission(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    claim = web_api._claim_persistent_audio
    loader = Mock()

    async def stop_while_claiming(*args, **kwargs):
        assert not sidecar.live and not sidecar.starts
        result = await claim(*args, **kwargs)
        assert ctl.request_async_stop_listening()["stopAccepted"]
        return result

    monkeypatch.setattr(web_api, "_claim_persistent_audio", stop_while_claiming)
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", loader)
    assert await ctl.start_listening() is None
    if ctl._background_stop_task:
        await ctl._background_stop_task
    assert ctl._persistent_audio_claim is None
    assert sidecar.prewarms == [400]
    assert not sidecar.starts and not received and not loader.called


@pytest.mark.asyncio
async def test_stop_before_first_live_block_does_not_commit_prebuffer_as_ready(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    loop = asyncio.get_running_loop()
    waiting = asyncio.Event()
    loader = Mock(side_effect=AssertionError("cancelled start loaded the runtime"))
    speak = sidecar.speak
    speak()
    with monkeypatch.context() as patch:
        patch.setattr(sidecar, "speak", lambda: loop.call_soon_threadsafe(waiting.set))
        patch.setattr(web_api, "_load_scriber_pipeline_runtime", loader)
        start = asyncio.create_task(ctl.start_listening())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=15)
            await asyncio.to_thread(sidecar.wait_for_reader)
            snapshot = ctl._mic_prewarm.diagnostic_snapshot()
            assert snapshot["adoptionPending"] and snapshot["adoptionCommitCount"] == 0
            assert not ctl._show_recording_overlay_async.called
            assert ctl.request_async_stop_listening()["stopAccepted"]
        finally:
            speak()
        await asyncio.wait_for(asyncio.gather(start, ctl._background_stop_task), timeout=15)
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert not received and not loader.called
    assert not sidecar.live and ctl._persistent_audio_claim is None
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == [3]


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("ptt", [False, True])
@pytest.mark.parametrize("stop_during_open", [False, True])
async def test_stop_wakes_provisional_capture_without_a_live_frame(monkeypatch, cold_mic, warm, ptt, stop_during_open):
    ctl, sidecar, received, complete = cold_mic
    loop = asyncio.get_running_loop()
    waiting, stopped = asyncio.Event(), asyncio.Event()
    release_open = threading.Event()
    native, speak = sidecar.shell, sidecar.speak
    speak()
    if warm:
        monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)

    def observe_stop(command, payload, **kwargs):
        response = native(command, payload, **kwargs)
        if command == "audioCaptureStart" and stop_during_open:
            assert release_open.wait(15)
        if command == "audioCaptureStop":
            loop.call_soon_threadsafe(stopped.set)
        return response

    with monkeypatch.context() as patch:
        patch.setenv("SCRIBER_RUST_AUDIO_FIRST_FRAME_TIMEOUT_SEC", "10")
        patch.setattr(sidecar, "shell", observe_stop)
        patch.setattr(sidecar, "speak", lambda: loop.call_soon_threadsafe(waiting.set))
        press = PushToTalkCommand("gesture", 1) if ptt else None
        start = asyncio.create_task(ctl.start_live_mic(LiveMicStartCommand(False, None, False, press)))
        await asyncio.wait_for(waiting.wait(), 15)
        if not stop_during_open:
            await asyncio.to_thread(sidecar.wait_for_reader)
        assert ctl._mic_prewarm.diagnostic_snapshot()["adoptionPending"]
        release = PushToTalkCommand("gesture", 2) if ptt else None
        assert ctl.request_live_mic_stop(release).payload["stopScheduled"]
        try:
            # Let the bound Stop callback run before the native ID arrives.
            await asyncio.sleep(0)
            release_open.set()
            await asyncio.wait_for(stopped.wait(), 15)
        finally:
            release_open.set()
            if sidecar.live:
                speak()  # Allow a broken implementation to clean up on failure.
            await asyncio.wait_for(asyncio.gather(start, ctl._background_stop_task), 15)
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert not sidecar.live and not received and not ctl._show_recording_overlay_async.called
    assert not ctl._persistent_audio_claim and not ctl._pending_live_mic_native_cleanup
    assert ctl._mic_prewarm.diagnostic_snapshot()["adoptionCommitCount"] == 0
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert received == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize(("warm", "reuse_client"), [(False, True), (True, True), (True, False)])
@pytest.mark.parametrize("stop", [False, True])
async def test_provisional_adoption_waits_for_confirmed_stop_before_rearming(
    monkeypatch, cold_mic, warm, reuse_client, stop
):
    ctl, sidecar, received, complete = cold_mic
    loop = asyncio.get_running_loop()
    waiting = asyncio.Event()
    acknowledge = threading.Event()
    manager = ctl._mic_prewarm
    native, speak = sidecar.shell, sidecar.speak
    attempts = []
    speak()  # The native capture receives only PREBUFFER, never a live block.
    if warm:
        monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)

    def stall_first_live():
        if len(sidecar.starts) == 1:
            loop.call_soon_threadsafe(waiting.set)
        else:
            speak()

    def shell(command, payload, **kwargs):
        if command == "audioCaptureStop" and not acknowledge.is_set():
            attempts.append(payload["streamId"])
            raise TimeoutError("synthetic capture still active")
        if command == "audioPrewarmStatus":
            return {"success": True, "payload": {"active": False, "reason": "noActivePrewarm"}}
        response = native(command, payload, **kwargs)
        if command == "audioCaptureStart":
            response["payload"]["wasapiClientReused"] = reuse_client
        return response

    monkeypatch.setenv("SCRIBER_RUST_AUDIO_FIRST_FRAME_TIMEOUT_SEC", "0.25")
    monkeypatch.setattr(sidecar, "speak", stall_first_live)
    monkeypatch.setattr(sidecar, "shell", shell)
    monkeypatch.setattr(manager, "_shell_call", shell)
    start = asyncio.create_task(ctl.start_listening())
    try:
        await asyncio.wait_for(waiting.wait(), 15)
        await asyncio.to_thread(sidecar.wait_for_reader)
        assert manager.diagnostic_snapshot()["adoptionPending"] and not received
        runner = ctl._pipeline_task if warm else start
        if stop:
            assert ctl.request_live_mic_stop().payload["stopScheduled"]
            await asyncio.wait_for(ctl._background_stop_task, 15)
        await asyncio.wait_for(asyncio.gather(start, runner, return_exceptions=True), 15)
        await ctl._wait_for_detached_tasks()
        if ctl._mic_prewarm_task:
            await ctl._mic_prewarm_task
        assert len(attempts) >= 2 and set(attempts) == {"capture-1"}
        assert ctl._pending_live_mic_native_cleanup and ctl._persistent_audio_claim
        assert sidecar.live and not received
        assert sidecar.idle is None and sidecar.prewarms == [400]
    finally:
        acknowledge.set()
        await ctl.stop_listening()
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert not sidecar.live and ctl._persistent_audio_claim is None
    assert ctl._pending_live_mic_native_cleanup is None and manager.is_active
    assert sidecar.lease == 2 and sidecar.idle is not None and manager._prewarm_id == "idle-2"
    if warm and reuse_client:
        assert sidecar.stops[-1].get("demoteToPrewarm") and sidecar.prewarms == [400]
    else:
        assert sidecar.prewarms == [400, 400]
    # Each stream ID has its own frame pipe. Only new idle PCM can survive.
    sidecar.blocks = queue.Queue()
    speak()
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert sidecar.starts == ["idle-1", "idle-2"] and received == [2, 3]


@pytest.mark.asyncio
async def test_rejected_native_start_preserves_the_retryable_microphone_error(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    shell = sidecar.shell
    loader = Mock(side_effect=AssertionError("failed capture loaded the runtime"))

    def reject_capture(command, payload, **kwargs):
        if command == "audioCaptureStart":
            return {"success": False, "errorCode": "syntheticPrivateDeviceDetail"}
        if command == "audioPrewarmStatus":
            return {"success": True, "payload": {"active": True, "prewarmId": payload["prewarmId"]}}
        return shell(command, payload, **kwargs)

    monkeypatch.setattr(sidecar, "shell", reject_capture)
    monkeypatch.setattr(ctl._mic_prewarm, "_shell_call", reject_capture)
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", loader)
    logs = Mock()
    monkeypatch.setattr(microphone, "logger", logs)
    error = await ctl.start_listening()
    assert error.provider == "microphone" and error.code == "rustAudioCaptureStartFailed"
    assert error.retryable and "syntheticPrivateDeviceDetail" not in error.message
    assert "syntheticPrivateDeviceDetail" not in str(logs.mock_calls)
    assert ctl._mic_prewarm.diagnostic_snapshot()["adoptionRollbackCount"] == 1
    assert ctl._mic_prewarm.is_active and ctl._persistent_audio_claim is None
    assert not received and not loader.called and not ctl._show_recording_overlay_async.called


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "cancel", "import_failure", "constructor_failure"])
async def test_aborted_cold_start_discards_pcm_and_returns_same_client(monkeypatch, cold_mic, action):
    ctl, sidecar, received, complete = cold_mic
    loop = asyncio.get_running_loop()
    blocked = asyncio.Event()
    release = threading.Event()

    def delayed_load():
        if web_api.ScriberPipeline is None:
            for _ in range(80):
                sidecar.speak()
            loop.call_soon_threadsafe(blocked.set)
            assert release.wait(15)
            if action == "import_failure":
                raise RuntimeError("synthetic failed import")
            web_api.ScriberPipeline = pipeline.ScriberPipeline
        return web_api.ScriberPipeline

    constructor = Mock(side_effect=RuntimeError("synthetic failed constructor"))
    with monkeypatch.context() as patch:
        patch.setattr(web_api, "_load_scriber_pipeline_runtime", delayed_load)
        patch.setattr(web_api, "_create_scriber_pipeline", constructor)
        start = asyncio.create_task(ctl.start_listening())
        try:
            await asyncio.wait_for(blocked.wait(), timeout=15)
            assert sidecar.live and not received
            assert ctl._persistent_audio_claim is not None
            assert not ctl._show_recording_overlay_async.called
            if action == "stop":
                assert ctl.request_async_stop_listening()["stopAccepted"]
                stop = ctl._background_stop_task
            elif action == "cancel":
                start.cancel()
        finally:
            release.set()
        if action == "stop":
            await asyncio.wait_for(asyncio.gather(start, stop), timeout=15)
        elif action == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await start
        else:
            with pytest.raises(RuntimeError, match="synthetic failed"):
                await start
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert constructor.call_count == int(action == "constructor_failure")
    assert not received and not sidecar.live
    assert sidecar.stops == [{"streamId": "capture-1", "demoteToPrewarm": True}]
    assert sidecar.prewarms == [400]
    assert ctl._persistent_audio_claim is None
    assert ctl._mic_prewarm.is_active
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert sidecar.starts == ["idle-1", "idle-2"]
    assert received == [82]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["session", "analyzers"])
async def test_stop_during_pipeline_setup_never_reopens_or_forwards_audio(monkeypatch, cold_mic, stage):
    ctl, sidecar, received, _complete = cold_mic
    blocked = asyncio.Event()
    release = asyncio.Event()
    resumed = asyncio.Event()
    stopping = asyncio.Event()
    confirm_stop = threading.Event()
    shell = sidecar.shell
    loop = asyncio.get_running_loop()

    def held_stop(command, payload, **kwargs):
        if command == "audioCaptureStop":
            loop.call_soon_threadsafe(stopping.set)
            assert confirm_stop.wait(15)
        return shell(command, payload, **kwargs)

    @contextlib.asynccontextmanager
    async def delayed_session(_pipeline):
        if stage == "session":
            blocked.set()
            await release.wait()
            resumed.set()
        yield None

    async def delayed_analyzers(**kwargs):
        if stage == "analyzers":
            blocked.set()
            await release.wait()
            resumed.set()

    unexpected = Mock(side_effect=AssertionError("activation after stop"))
    monkeypatch.setattr(sidecar, "shell", held_stop)
    monkeypatch.setattr(pipeline.ScriberPipeline, "_provider_session", delayed_session)
    monkeypatch.setattr(pipeline, "_load_live_analyzers", delayed_analyzers)
    if stage == "session":
        monkeypatch.setattr(pipeline.ScriberPipeline, "_create_stt_service", unexpected)
    else:
        monkeypatch.setattr(pipeline, "WorkerRunner", unexpected)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(blocked.wait(), timeout=15)
    assert sidecar.live and not received
    worker = ctl._pipeline_task
    microphone_input = ctl._pipeline.audio_input
    assert not microphone_input._queue.empty()
    stop = asyncio.create_task(ctl.stop_listening())
    try:
        await asyncio.wait_for(stopping.wait(), timeout=15)
        release.set()
        await asyncio.wait_for(resumed.wait(), timeout=15)
    finally:
        confirm_stop.set()
    results = await asyncio.wait_for(asyncio.gather(stop, worker, return_exceptions=True), timeout=15)
    assert not unexpected.called
    assert results[0] is None
    assert results[1] is None or isinstance(results[1], asyncio.CancelledError)
    assert sidecar.starts == ["idle-1"] and not sidecar.live and not received
    assert microphone_input._queue.empty()
    assert ctl._persistent_audio_claim is None


@pytest.mark.asyncio
@pytest.mark.parametrize("warm_runtime", [False, True])
@pytest.mark.parametrize("stop_while_loading", [False, True])
async def test_visible_recording_requires_a_streaming_consumer(monkeypatch, cold_mic, warm_runtime, stop_while_loading):
    ctl, sidecar, received, _complete = cold_mic
    native_ready, loading, consumer_entered, ready = (asyncio.Event() for _ in range(4))
    load_analyzer, start_consumer = asyncio.Event(), asyncio.Event()
    open_capture = microphone.MicrophoneInput._open_capture_source_async
    drain = microphone.MicrophoneInput._drain_queue
    if warm_runtime:
        monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)
    monkeypatch.setattr(Config, "MIC_AUTO_STOP_ENABLED", True)
    monkeypatch.setattr(pipeline, "_create_vad_analyzer", lambda **_kwargs: None)

    async def opened(mic):
        await open_capture(mic)
        native_ready.set()

    async def delayed_silero(*, silero, smart_turn):
        assert silero
        loading.set()
        await load_analyzer.wait()

    async def delayed_consumer(mic):
        consumer_entered.set()
        await start_consumer.wait()
        await drain(mic)

    def on_recording(*, session_id):
        # A stop requested by the visibility callback itself must still drain
        # all earlier PCM, even before the sink has processed a single frame.
        ctl.request_live_mic_stop(expected_session_id=session_id)
        ready.set()

    def assert_preparing():
        assert ctl._recording_state_machine.state is web_api.RecordingState.INITIALIZING
        assert ctl._status != "Listening"
        assert not ready.is_set() and not received
        assert not ctl._hot_path_has_mark(session_id, "mic_ready")
        assert not ctl._hot_path_has_mark(session_id, "recording_state_visible")

    monkeypatch.setattr(microphone.MicrophoneInput, "_open_capture_source_async", opened)
    monkeypatch.setattr(microphone.MicrophoneInput, "_drain_queue", delayed_consumer)
    monkeypatch.setattr(pipeline, "_load_live_analyzers", delayed_silero)
    sidecar.last = 17000
    for _ in range(5):
        sidecar.speak()
    assert await ctl.start_listening() is None
    session_id = ctl._session_id
    tracer = ctl._hot_path_tracers[session_id]
    try:
        await asyncio.wait_for(asyncio.gather(loading.wait(), native_ready.wait()), 15)
        for _ in range(30):
            sidecar.speak()
        await asyncio.to_thread(sidecar.wait_for_reader)
        assert ctl._pipeline.audio_input._queue.qsize() == 36
        assert ctl._hot_path_has_mark(session_id, "first_audible_audio_frame")
        assert not ctl._show_recording_overlay_async.called
        assert_preparing()
        ctl._show_recording_overlay_async.side_effect = on_recording
        if stop_while_loading:
            assert ctl.request_live_mic_stop(expected_session_id=session_id).payload["stopScheduled"]
        else:
            load_analyzer.set()
            await asyncio.wait_for(consumer_entered.wait(), 15)
            assert_preparing()
            start_consumer.set()
            await asyncio.wait_for(ready.wait(), 15)
            assert ctl._hot_path_has_mark(session_id, "mic_ready")
            assert ctl._hot_path_has_mark(session_id, "recording_state_visible")
        assert await asyncio.wait_for(ctl._background_stop_task, 15) is None
    finally:
        load_analyzer.set()
        start_consumer.set()
    assert ctl._show_recording_overlay_async.call_count == int(not stop_while_loading)
    assert received == ([] if stop_while_loading else list(range(17001, 17037)))
    assert not sidecar.live and ctl._persistent_audio_claim is None
    marks = tracer.marks()
    assert marks["activation_received"] <= marks["first_audio_frame"] <= marks["first_audible_audio_frame"]
    assert marks["prewarm_attach_started"] <= marks["first_live_frame_ready"]
    if warm_runtime:
        assert marks["pipeline_constructed"] <= marks["first_live_frame_ready"]
    else:
        assert marks["first_live_frame_ready"] <= marks["pipeline_constructed"]
    if stop_while_loading:
        assert "mic_ready" not in marks and "recording_state_visible" not in marks
    else:
        assert marks["first_live_frame_ready"] <= marks["mic_ready"] <= marks["recording_state_visible"]
        assert marks["recording_state_visible"] <= marks["capture_stopped"] <= marks["session_finished"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_kind", ["direct", "request", "scoped", "toggle"])
async def test_stop_of_active_session_drains_every_block_through_native_eos(monkeypatch, cold_mic, stop_kind):
    ctl, sidecar, received, complete = cold_mic
    shell = sidecar.shell

    def with_native_tail(command, payload, **kwargs):
        if command == "audioCaptureStop" and sidecar.live:
            for _ in range(10):
                sidecar.speak()
        return shell(command, payload, **kwargs)

    monkeypatch.setattr(sidecar, "shell", with_native_tail)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert received == [1]
    for _ in range(20):
        sidecar.speak()
    if stop_kind == "direct":
        assert (await asyncio.wait_for(ctl.stop_live_mic(), 15)).status == 200
    else:
        if stop_kind == "toggle":
            ctl._ignore_toggle_stop_until = 0
            result = await ctl.resolve_live_mic_toggle()
        else:
            result = ctl.request_live_mic_stop(expected_session_id=ctl._session_id if stop_kind == "scoped" else None)
        assert result.payload["stopAccepted"]
        assert await asyncio.wait_for(ctl._background_stop_task, 15) is None
    assert received == list(range(1, 32))
    assert not sidecar.live and ctl._persistent_audio_claim is None
    assert sidecar.stops == [{"streamId": "capture-1", "demoteToPrewarm": True}]


@pytest.mark.asyncio
async def test_missing_native_eos_reports_one_failure_and_observes_the_retired_runner(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    runner, record = ctl._pipeline_task, ctl._current
    observed = Mock(wraps=runner.exception)
    monkeypatch.setattr(runner, "exception", observed)
    source = ctl._pipeline.audio_input._frame_source
    monkeypatch.setattr(source, "_end_of_stream_wait_seconds", 0.02)
    # The shell acknowledges stop, but its pipe ends without the promised EOS.
    monkeypatch.setattr(sidecar, "_frame", lambda *_args: sidecar.blocks.put(b""))
    error = await asyncio.wait_for(ctl.stop_listening(), 15)
    assert error is not None and record.status == "failed"
    assert received == [1] and record.content_text() == ""
    assert ctl._persistent_audio_claim is None and not ctl._is_stopping
    ctl._notify_live_mic_failure_async.assert_called_once()
    done, _ = await asyncio.wait((runner,), timeout=15)
    assert runner in done and not runner.cancelled()
    observed.assert_called_once_with()
    with pytest.raises(RuntimeError, match="Microphone audio capture did not finish cleanly"):
        await runner


@pytest.mark.asyncio
async def test_device_resolution_completing_after_stop_cannot_open_another_stream(cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    loop = asyncio.get_running_loop()
    waiting, release = asyncio.Event(), threading.Event()

    def resolve():
        loop.call_soon_threadsafe(waiting.set)
        assert release.wait(15)
        return "default"

    mic = microphone.MicrophoneInput(
        sample_rate=Config.SAMPLE_RATE,
        channels=Config.CHANNELS,
        block_size=160,  # Reject the leased route before resolving its replacement.
        keep_alive=True,
        prewarm_manager=ctl._mic_prewarm,
        fresh_device_resolver=resolve,
        on_ready=Mock(),
    )
    opening = asyncio.create_task(mic.pre_start_capture())
    try:
        await asyncio.wait_for(waiting.wait(), 15)
        await asyncio.wait_for(mic.stop(close_stream=True), 15)
    finally:
        release.set()
    try:
        await asyncio.wait_for(opening, 15)
        assert not sidecar.starts and not sidecar.live and not received
        assert not mic.on_ready.called and not mic._pre_started
    finally:
        if sidecar.live:
            await mic.stop(close_stream=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stage", ["during_native_stop", "after_native_stop", "manual_before_open", "manual_after_request"]
)
async def test_late_pipecat_start_frame_cannot_reopen_or_drain_a_stopped_session(monkeypatch, cold_mic, stage):
    ctl, sidecar, received, _complete = cold_mic
    loop = asyncio.get_running_loop()
    waiting, activate, resumed, stopping = (asyncio.Event() for _ in range(4))
    confirm = threading.Event()
    start = microphone.MicrophoneInput.start
    stop_capture = microphone.MicrophoneInput.stop_capture_for_finalization
    stop_source = microphone.MicrophoneInput._stop_capture_source_blocking
    if stage.startswith("manual"):
        ctl._mic_prewarm.stop(reason="test_always_on_disabled")
        monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
        monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0)
        monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)

    async def hold_start(mic, frame):
        waiting.set()
        await activate.wait()
        try:
            await start(mic, frame)
        finally:
            resumed.set()

    def held_receipt(mic, **kwargs):
        if stage == "during_native_stop":
            loop.call_soon_threadsafe(stopping.set)
            assert confirm.wait(15)
        stop_source(mic, **kwargs)

    async def notify_stopped(mic, **kwargs):
        await stop_capture(mic, **kwargs)
        stopping.set()

    monkeypatch.setattr(microphone.MicrophoneInput, "start", hold_start)
    monkeypatch.setattr(microphone.MicrophoneInput, "_stop_capture_source_blocking", held_receipt)
    monkeypatch.setattr(microphone.MicrophoneInput, "stop_capture_for_finalization", notify_stopped)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(waiting.wait(), 15)
    mic = ctl._pipeline.audio_input
    expected_starts = [] if stage.startswith("manual") else ["idle-1"]
    assert sidecar.starts == expected_starts
    stop = asyncio.create_task(ctl.stop_live_mic(), eager_start=True)
    try:
        if stage != "manual_after_request":
            await asyncio.wait_for(stopping.wait(), 15)
        activate.set()
        await asyncio.wait_for(resumed.wait(), 15)
        started_consumer = mic._consumer_task is not None
    finally:
        activate.set()
        confirm.set()
    result = await asyncio.wait_for(stop, 15)
    assert sidecar.starts == expected_starts and not sidecar.live
    assert not started_consumer and not received
    assert result.status == 200 and not ctl._notify_live_mic_failure_async.called
    assert mic._queue.empty() and ctl._persistent_audio_claim is None


@pytest.mark.asyncio
async def test_failed_import_retains_exact_producer_until_native_stop_confirmation(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    sidecar.unconfirmed_stops = 2
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", Mock(side_effect=RuntimeError("import failed")))
    with pytest.raises(RuntimeError, match="import failed"):
        await ctl.start_listening()
    assert ctl._persistent_audio_claim is not None
    assert ctl._pending_live_mic_native_cleanup[1].native_audio_stop_confirmed() is False
    assert sidecar.prewarms == [400]
    assert not received and not ctl._is_listening
    claim = ctl._persistent_audio_claim
    assert (await ctl.start_live_mic(LiveMicStartCommand(False, None, False))).status == 400
    assert not await ctl._sync_idle_mic_prewarm_after_settings()
    assert not await ctl._sync_idle_mic_prewarm_after_settings(force_route_restart=True)
    await ctl._run_mic_watchdog_check()
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert sidecar.prewarms == [400] and ctl._persistent_audio_claim == claim
    assert await ctl.stop_listening() is None
    assert [item["streamId"] for item in sidecar.stops] == ["capture-1"] * 3
    assert ctl._persistent_audio_claim is None
    assert ctl._pending_live_mic_native_cleanup is None


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_receipt", [False, True])
async def test_cold_buffer_from_failed_start_never_becomes_idle_history(monkeypatch, cold_mic, lost_receipt):
    ctl, sidecar, received, complete = cold_mic
    ctl._mic_prewarm.stop(reason="test_always_on_disabled")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120)
    sidecar.unconfirmed_prewarm_stops = int(lost_receipt)
    resume = ctl._resume_idle_mic_prewarm_after_capture
    resume_generations = []

    def observe_resume():
        resume_generations.append(ctl._live_mic_start_in_progress_generation)
        resume()

    monkeypatch.setattr(ctl, "_resume_idle_mic_prewarm_after_capture", observe_resume)

    def failed_load():
        assert sidecar.prewarms[-1] == 6000
        for _ in range(80):
            sidecar.speak()
        raise RuntimeError("synthetic failed import")

    with monkeypatch.context() as patch:
        patch.setattr(web_api, "_load_scriber_pipeline_runtime", failed_load)
        with pytest.raises(RuntimeError, match="synthetic failed import"):
            await ctl.start_listening()
    if lost_receipt:
        assert ctl._persistent_audio_claim is not None
        assert ctl._pending_live_mic_native_cleanup is not None
        assert sidecar.prewarms == [400, 6000]
        assert await ctl.stop_listening() is None
    assert ctl._persistent_audio_claim is None
    assert ctl._pending_live_mic_native_cleanup is None
    assert resume_generations == [None]
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert sidecar.prewarms == [400, 6000, 400] and sidecar.idle is not None and not sidecar.idle
    assert not received
    # A background import may have succeeded before the user tries again.
    monkeypatch.setattr(web_api, "ScriberPipeline", pipeline.ScriberPipeline)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=15)
    assert received == [81]
    assert sidecar.prewarm_stops == ["idle-1"] + ["idle-2"] * (1 + lost_receipt)
    assert sidecar.prewarms == [400, 6000, 400]


@pytest.mark.asyncio
async def test_rejected_manual_ring_cannot_block_a_later_always_on_enable(monkeypatch, cold_mic):
    ctl, sidecar, received, _complete = cold_mic
    ctl._mic_prewarm.stop(reason="test_always_on_disabled")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0)
    denied = Mock(return_value={"success": False, "errorCode": "accessDenied"})
    with monkeypatch.context() as patch:
        patch.setattr(ctl._mic_prewarm, "_shell_call", denied)
        patch.setattr(web_api, "_load_scriber_pipeline_runtime", Mock(side_effect=RuntimeError("failed import")))
        with pytest.raises(RuntimeError, match="failed import"):
            await ctl.start_listening()
    assert denied.call_args.args[0] == "audioPrewarmStart"
    assert not received and sidecar.idle is None and ctl._persistent_audio_claim is None

    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", True)
    assert await ctl._sync_idle_mic_prewarm_after_settings()
    assert sidecar.prewarms == [400, 400] and sidecar.idle is not None


def _fill_manual_cold_ring(monkeypatch, ctl, sidecar, *, cooldown, frames):
    ctl._mic_prewarm.stop(reason="test_always_on_disabled")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", cooldown)
    load = web_api._load_scriber_pipeline_runtime

    def blocked_import():
        if web_api.ScriberPipeline is None:
            assert sidecar.prewarms[-1] == 6000
            for _ in range(frames):
                sidecar.speak()
        return load()

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", blocked_import)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_mic", [(400, 128)], indirect=True)
@pytest.mark.parametrize("frames", [512, 750])
async def test_full_manual_cold_ring_fits_before_consumer_start(monkeypatch, cold_mic, frames):
    ctl, sidecar, received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=0, frames=frames)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert await ctl.stop_listening() is None
    assert received == list(range(1, frames + 2))
    assert not sidecar.live and ctl._persistent_audio_claim is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown", [0, 120])
@pytest.mark.parametrize("lost_receipt", [False, True])
async def test_stop_before_manual_ring_adoption_retires_only_that_ring(monkeypatch, cold_mic, cooldown, lost_receipt):
    ctl, sidecar, received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=cooldown, frames=80)
    sidecar.unconfirmed_prewarm_stops = int(lost_receipt)
    assert await ctl.start_listening() is None
    claim = ctl._persistent_audio_claim
    session_id, owner, record = ctl._session_id, ctl._pipeline, ctl._current
    assert claim.owner_id == session_id and len(sidecar.idle) == 80
    assert ctl.request_live_mic_stop(expected_session_id=session_id).payload["stopScheduled"]
    error = await asyncio.wait_for(ctl._background_stop_task, 15)
    assert not sidecar.starts and not received
    assert sidecar.prewarm_stops == ["idle-1", "idle-2"]
    if lost_receipt:
        assert error.code == "recording_cleanup_pending" and record.status == "failed"
        assert ctl._persistent_audio_claim == claim
        assert ctl._pending_live_mic_native_cleanup == (session_id, owner)
        assert not await ctl._sync_idle_mic_prewarm_after_settings()
        assert (await ctl.start_live_mic(LiveMicStartCommand(False, None, False))).status == 400
        assert sidecar.prewarms == [400, 6000]
        assert sidecar.prewarm_stops == ["idle-1", "idle-2"]
        assert await ctl.stop_listening() is None
    else:
        assert error is None
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert ctl._persistent_audio_claim is None and ctl._pending_live_mic_native_cleanup is None
    assert sidecar.prewarm_stops == ["idle-1"] + ["idle-2"] * (1 + lost_receipt)
    assert (sidecar.idle is not None) == bool(cooldown)
    assert not sidecar.idle
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert received == [81]


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_lost", [False, True])
@pytest.mark.parametrize("lost_receipt", [False, True])
async def test_emergency_stop_before_adoption_keeps_the_native_ring_owned(
    monkeypatch, cold_mic, lease_lost, lost_receipt
):
    ctl, sidecar, received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=120, frames=80)
    entered = asyncio.Event()

    @contextlib.asynccontextmanager
    async def blocked_session(_pipeline):
        if not entered.is_set():
            entered.set()
            await asyncio.Future()
        yield None

    monkeypatch.setattr(pipeline.ScriberPipeline, "_provider_session", blocked_session)
    sidecar.unconfirmed_prewarm_stops = int(lost_receipt)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(entered.wait(), 15)
    claim = ctl._persistent_audio_claim
    owner = ctl._pipeline
    if lease_lost:
        admission = web_api._audio_admission_owner(ctl)
        await asyncio.wait_for(admission.note_loss(claim, reason="lease_expired"), 15)
    else:
        stopped = await ctl._emergency_stop_pipeline(session_id=claim.owner_id)
        assert stopped == (not lost_receipt)
        if lost_receipt:
            assert ctl._pending_live_mic_native_cleanup == (claim.owner_id, owner)
            assert ctl._persistent_audio_claim == claim and not received
            assert await ctl.stop_listening() is None
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert sidecar.prewarm_stops == ["idle-1"] + ["idle-2"] * (1 + lost_receipt)
    assert not sidecar.idle and not sidecar.live and not received
    assert ctl._persistent_audio_claim is None and ctl._pending_live_mic_native_cleanup is None
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert received == [81]


@pytest.mark.asyncio
async def test_retired_finalizer_cannot_close_a_successors_manual_ring(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=0, frames=12)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    first, stop = ctl._pipeline, ctl._stop_live_pipeline
    released, finalize, blocked, adopt = (asyncio.Event() for _ in range(4))

    async def hold_finalizer(owner, **kwargs):
        await stop(owner, **kwargs)
        if owner is first:
            released.set()
            await finalize.wait()

    @contextlib.asynccontextmanager
    async def hold_successor(_pipeline):
        blocked.set()
        await adopt.wait()
        yield None

    monkeypatch.setattr(ctl, "_stop_live_pipeline", hold_finalizer)
    old_stop = asyncio.create_task(ctl.stop_listening())
    try:
        await asyncio.wait_for(released.wait(), 15)
        assert ctl._persistent_audio_claim is None and not ctl._is_stopping
        assert received == list(range(1, 14))
        received.clear()
        complete.clear()
        monkeypatch.setattr(web_api, "ScriberPipeline", None)
        monkeypatch.setattr(pipeline.ScriberPipeline, "_provider_session", hold_successor)
        assert await ctl.start_listening() is None
        await asyncio.wait_for(blocked.wait(), 15)
        successor = ctl._persistent_audio_claim
        assert successor.owner_id == ctl._session_id and ctl._mic_prewarm.requires_capture_cleanup
        finalize.set()
        assert await asyncio.wait_for(old_stop, 15) is None
        assert ctl._persistent_audio_claim == successor and not ctl._pending_live_mic_native_cleanup
        assert list(sidecar.idle) == list(range(14, 26))
    finally:
        finalize.set()
        adopt.set()
        await asyncio.wait_for(old_stop, 15)
    await asyncio.wait_for(complete.wait(), 15)
    assert received == list(range(14, 27))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["startup", "settings", "scheduled", "route", "before_resume", "before_start"])
async def test_queued_idle_worker_cannot_replace_cold_capture(monkeypatch, cold_mic, operation):
    ctl, sidecar, received, complete = cold_mic
    manager = ctl._mic_prewarm
    loop = asyncio.get_running_loop()
    waiting, dispatch, importing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finish_import = threading.Event()
    release_worker = threading.Event()
    to_thread = asyncio.to_thread
    load = web_api._load_scriber_pipeline_runtime

    async def deferred(worker, *args, **kwargs):
        if not waiting.is_set() and not operation.startswith("before_"):
            waiting.set()
            await dispatch.wait()
        return await to_thread(worker, *args, **kwargs)

    def blocked_import():
        loop.call_soon_threadsafe(importing.set)
        assert finish_import.wait(15)
        return load()

    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", blocked_import)
    monkeypatch.setattr(asyncio, "to_thread", deferred)
    if operation.startswith("before_"):
        # Already dispatched and past the controller check. The manager
        # must recheck inside its state lock, including on a fresh route.
        name = "start" if operation == "before_start" else "resume_after_active_capture"
        original = getattr(manager, name)
        if name == "start":
            manager.stop(reason="test_no_initial_lease")

        def delayed_worker(**kwargs):
            loop.call_soon_threadsafe(waiting.set)
            assert release_worker.wait(15)
            return original(**kwargs)

        monkeypatch.setattr(manager, name, delayed_worker)
    if operation == "startup":
        manager.stop(reason="test_no_initial_lease")
        idle = asyncio.create_task(ctl._sync_startup_idle_mic_prewarm(), name="idle_test")
    elif operation == "scheduled":
        ctl._schedule_idle_mic_prewarm()
        idle = ctl._mic_prewarm_task
    else:
        idle = asyncio.create_task(
            ctl._sync_idle_mic_prewarm_after_settings(force_route_restart=operation == "route"), name="idle_test"
        )
    await asyncio.wait_for(waiting.wait(), 15)
    start = asyncio.create_task(ctl.start_listening())
    try:
        await asyncio.wait_for(importing.wait(), 15)
        assert sidecar.live and not ctl._is_listening
        attached = manager.diagnostic_snapshot()["activeCaptureAttached"]
        dispatch.set()
        release_worker.set()
        await asyncio.wait_for(idle, 15)
        assert sidecar.prewarms == [400]
        assert manager.diagnostic_snapshot()["activeCaptureAttached"] is attached
        for _ in range(10):
            sidecar.speak()
    finally:
        dispatch.set()
        release_worker.set()
        finish_import.set()
        await asyncio.wait_for(start, 15)
    await asyncio.wait_for(complete.wait(), 15)
    assert received == list(range(1, 12))


@pytest.mark.asyncio
async def test_queued_post_recording_expiry_cannot_clear_a_pending_adoption(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=120, frames=0)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    assert await ctl.stop_listening() is None
    if ctl._mic_prewarm_task:
        await ctl._mic_prewarm_task
    assert ctl._mic_post_recording_prewarm_handle and sidecar.idle is not None
    for _ in range(5):
        sidecar.speak()
    received.clear()
    complete.clear()
    waiting, dispatch, adopting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    to_thread = asyncio.to_thread

    async def deferred(worker, *args, **kwargs):
        if asyncio.current_task().get_name() == "mic_post_recording_prewarm_expire":
            waiting.set()
            await dispatch.wait()
        return await to_thread(worker, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", deferred)
    ctl._cancel_post_recording_mic_prewarm_timer()
    ctl._expire_post_recording_mic_prewarm()
    expiry = ctl._mic_post_recording_prewarm_stop_task
    await asyncio.wait_for(waiting.wait(), 15)
    speak = sidecar.speak
    monkeypatch.setattr(sidecar, "speak", lambda: loop.call_soon_threadsafe(adopting.set))
    try:
        assert await ctl.start_listening() is None
        await asyncio.wait_for(adopting.wait(), 15)
        assert ctl._mic_prewarm.diagnostic_snapshot()["adoptionPending"]
        dispatch.set()
        await asyncio.wait_for(expiry, 15)
        assert ctl._mic_prewarm.diagnostic_snapshot()["adoptionPending"]
    finally:
        dispatch.set()
        speak()
    await asyncio.wait_for(complete.wait(), 15)
    assert received == list(range(2, 8))


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["checking", "rejected", "expired_before_rejection", "late_resume"])
async def test_temporary_mic_expiry_survives_an_unadmitted_start(monkeypatch, cold_mic, stage):
    ctl, sidecar, _received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=120, frames=0)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), 15)
    blocked, resume, checking, finish = (asyncio.Event() for _ in range(4))
    to_thread = asyncio.to_thread

    async def hold_worker(worker, *args, **kwargs):
        task = asyncio.current_task().get_name()
        if (stage == "late_resume" and task == "mic_prewarm_sync") or (
            stage == "expired_before_rejection" and task == "mic_post_recording_prewarm_expire"
        ):
            blocked.set()
            await resume.wait()
        return await to_thread(worker, *args, **kwargs)

    async def hold_validation(_ctl):
        checking.set()
        await finish.wait()
        return None

    monkeypatch.setattr(asyncio, "to_thread", hold_worker)
    assert await ctl.stop_listening() is None
    pending = ctl._mic_prewarm_task
    if stage == "late_resume":
        await asyncio.wait_for(blocked.wait(), 15)
    elif pending:
        await asyncio.wait_for(pending, 15)
    monkeypatch.setattr(ctl, "_validate_live_provider_ready", Mock(side_effect=ValueError("not configured")))
    start = None
    try:
        if stage in {"checking", "rejected"}:
            monkeypatch.setattr(web_api, "_live_mic_audio_conflict", hold_validation)
            start = asyncio.create_task(ctl.start_listening())
            await asyncio.wait_for(checking.wait(), 15)
        # Fire the registered deadline without a wall-clock delay.
        ctl._mic_post_recording_prewarm_handle.cancel()
        ctl._expire_post_recording_mic_prewarm()
        expiry = ctl._mic_post_recording_prewarm_stop_task
        if stage == "expired_before_rejection":
            await asyncio.wait_for(blocked.wait(), 15)
            assert await ctl.start_listening() is not None
            resume.set()
        if expiry:
            await asyncio.wait_for(expiry, 15)
        if stage == "checking":
            assert ctl.request_async_stop_listening()["stopAccepted"]
    finally:
        finish.set()
        resume.set()
    if start:
        assert (await asyncio.wait_for(start, 15) is None) == (stage == "checking")
    if pending:
        await asyncio.wait_for(pending, 15)
    if ctl._background_stop_task:
        await asyncio.wait_for(ctl._background_stop_task, 15)
    assert sidecar.idle is None and not ctl._mic_prewarm.is_active
    assert not sidecar.live and ctl._persistent_audio_claim is None
    assert ctl._mic_post_recording_prewarm_handle is None


@pytest.mark.asyncio
async def test_two_successive_temporary_timeouts_close_the_latest_lease(monkeypatch, cold_mic):
    ctl, sidecar, received, complete = cold_mic
    _fill_manual_cold_ring(monkeypatch, ctl, sidecar, cooldown=120, frames=0)
    delayed, resume = asyncio.Event(), asyncio.Event()
    to_thread = asyncio.to_thread

    async def hold_first_expiry(worker, *args, **kwargs):
        if asyncio.current_task().get_name() == "mic_post_recording_prewarm_expire" and not delayed.is_set():
            delayed.set()
            await resume.wait()
        return await to_thread(worker, *args, **kwargs)

    async def dictate_and_expire():
        complete.clear()
        assert await ctl.start_listening() is None
        await asyncio.wait_for(complete.wait(), 15)
        assert await ctl.stop_listening() is None
        if ctl._mic_prewarm_task:
            await ctl._mic_prewarm_task
        assert ctl._mic_prewarm.is_active
        ctl._mic_post_recording_prewarm_handle.cancel()
        ctl._expire_post_recording_mic_prewarm()
        return ctl._mic_post_recording_prewarm_stop_task

    monkeypatch.setattr(asyncio, "to_thread", hold_first_expiry)
    first = await dictate_and_expire()
    try:
        await asyncio.wait_for(delayed.wait(), 15)
        second = await dictate_and_expire()
        assert second is not first
        await asyncio.wait_for(second, 15)
        assert sidecar.idle is None and not ctl._mic_prewarm.is_active
    finally:
        resume.set()
        await asyncio.wait_for(first, 15)
    assert received == [1, 2]
    assert sidecar.prewarm_stops == ["idle-1", "idle-4"]
    assert not sidecar.live and ctl._persistent_audio_claim is None
