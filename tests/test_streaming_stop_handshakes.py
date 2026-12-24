"""Regression tests for non-blocking streaming WebSocket close handshakes."""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest
from pipecat.clocks.system_clock import SystemClock
from pipecat.frames.frames import AudioRawFrame, EndFrame, StartFrame, TranscriptionFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessorSetup
from pipecat.utils.asyncio.task_manager import TaskManager, TaskManagerParams

from src.gemini_realtime_stt import GeminiTranscribeLiveSTTService
from src.meta_stt import MetaRealtimeSTTService
from src.modulate_stt import ModulateRealtimeSTTService
from src.pipeline import ScriberPipeline
from src.runtime.remote_cleanup import close_transport_in_background
from src.runtime.task_supervisor import AsyncTaskSupervisor
from src.smallest_stt import SmallestRealtimeSTTService
from src.soniox_realtime import SonioxSTTService


async def _setup_processor(processor) -> None:
    task_manager = TaskManager()
    task_manager.setup(TaskManagerParams(loop=asyncio.get_running_loop()))
    await processor.setup(FrameProcessorSetup(clock=SystemClock(), task_manager=task_manager, pipeline_worker=None))


@pytest.mark.asyncio
async def test_close_transport_in_background_runs_inline_without_or_with_sealed_supervisor():
    closed = False

    async def close() -> None:
        nonlocal closed
        closed = True

    await close_transport_in_background(close, None, name="inline_close")
    assert closed is True

    closed = False
    supervisor = AsyncTaskSupervisor(owner="sealed")
    supervisor.seal()
    await close_transport_in_background(close, supervisor, name="sealed_close")
    assert closed is True


@pytest.mark.asyncio
async def test_soniox_realtime_disconnect_does_not_wait_for_close_handshake():
    allow_close = asyncio.Event()
    close_started = asyncio.Event()
    closed = False

    class SlowCloseWs:
        async def close(self) -> None:
            nonlocal closed
            close_started.set()
            await allow_close.wait()
            closed = True

    service = SonioxSTTService(api_key="test-key")
    service._websocket = SlowCloseWs()
    supervisor = AsyncTaskSupervisor(owner="test")
    service.prepare_for_dictation(cleanup_tasks=supervisor)

    await asyncio.wait_for(service._disconnect_websocket(), timeout=0.5)
    assert service._websocket is None
    await asyncio.wait_for(close_started.wait(), timeout=0.5)
    assert closed is False

    allow_close.set()
    assert await supervisor.drain(timeout_seconds=1.0) == 0
    assert closed is True


@pytest.mark.asyncio
async def test_modulate_realtime_delivers_final_text_without_waiting_for_close_handshake():
    allow_close = asyncio.Event()
    close_started = asyncio.Event()

    class SlowCloseWs:
        def __init__(self) -> None:
            self.closed = False
            self._queue: asyncio.Queue[aiohttp.WSMessage] = asyncio.Queue()

        async def send_bytes(self, _data: bytes) -> None:
            return None

        async def send_str(self, _text: str) -> None:
            await self._queue.put(
                aiohttp.WSMessage(
                    aiohttp.WSMsgType.TEXT,
                    json.dumps({"type": "utterance", "utterance": {"text": "Final words"}}),
                    None,
                )
            )
            await self._queue.put(
                aiohttp.WSMessage(
                    aiohttp.WSMsgType.TEXT,
                    json.dumps({"type": "done", "duration_ms": 250}),
                    None,
                )
            )

        async def close(self) -> None:
            close_started.set()
            await allow_close.wait()
            self.closed = True

        def __aiter__(self):
            return self

        async def __anext__(self) -> aiohttp.WSMessage:
            return await self._queue.get()

    class FakeSession:
        def __init__(self, ws: SlowCloseWs) -> None:
            self._ws = ws

        async def ws_connect(self, *_args, **_kwargs) -> SlowCloseWs:
            return self._ws

    ws = SlowCloseWs()
    service = ModulateRealtimeSTTService(api_key="test-key", aiohttp_session=FakeSession(ws))
    await _setup_processor(service)
    supervisor = AsyncTaskSupervisor(owner="test")
    service.prepare_for_dictation(cleanup_tasks=supervisor)
    texts: list[str] = []

    async def capture(frame, _direction=FrameDirection.DOWNSTREAM) -> None:
        if isinstance(frame, TranscriptionFrame):
            texts.append(frame.text)

    service.push_frame = capture  # type: ignore[method-assign]
    await service.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    await service.process_frame(
        AudioRawFrame(audio=b"\x00" * 3200, sample_rate=16000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )
    await asyncio.wait_for(service.process_frame(EndFrame(), FrameDirection.DOWNSTREAM), timeout=0.5)
    assert texts == ["Final words"]
    await asyncio.wait_for(close_started.wait(), timeout=0.5)
    assert ws.closed is False

    allow_close.set()
    assert await supervisor.drain(timeout_seconds=1.0) == 0
    assert ws.closed is True
    await service.cleanup()


@pytest.mark.asyncio
async def test_smallest_realtime_detaches_close_and_skips_wait_when_close_stream_fails():
    allow_close = asyncio.Event()
    close_started = asyncio.Event()

    class SlowCloseWs:
        def __init__(self, *, fail_close_stream: bool = False) -> None:
            self.closed = False
            self._fail_close_stream = fail_close_stream
            self._queue: asyncio.Queue[aiohttp.WSMessage] = asyncio.Queue()

        async def send_bytes(self, _data: bytes) -> None:
            return None

        async def send_str(self, _text: str) -> None:
            if self._fail_close_stream:
                raise ConnectionResetError("broken socket")
            await self._queue.put(
                aiohttp.WSMessage(
                    aiohttp.WSMsgType.TEXT,
                    json.dumps({"status": "success", "transcript": "Hello", "is_final": True, "is_last": True}),
                    None,
                )
            )

        async def close(self) -> None:
            close_started.set()
            await allow_close.wait()
            self.closed = True

        def __aiter__(self):
            return self

        async def __anext__(self) -> aiohttp.WSMessage:
            return await self._queue.get()

    class FakeSession:
        def __init__(self, ws: SlowCloseWs) -> None:
            self._ws = ws

        async def ws_connect(self, *_args, **_kwargs) -> SlowCloseWs:
            return self._ws

    # 1. Normal stop detaches ws.close() after is_last
    ws = SlowCloseWs()
    service = SmallestRealtimeSTTService(api_key="test-key", aiohttp_session=FakeSession(ws))
    await _setup_processor(service)
    supervisor = AsyncTaskSupervisor(owner="test")
    service.prepare_for_dictation(cleanup_tasks=supervisor)
    texts: list[str] = []

    async def capture(frame, _direction=FrameDirection.DOWNSTREAM) -> None:
        if isinstance(frame, TranscriptionFrame):
            texts.append(frame.text)

    service.push_frame = capture  # type: ignore[method-assign]
    await service.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    await service.process_frame(
        AudioRawFrame(audio=b"\x00" * 3200, sample_rate=16000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )
    await asyncio.wait_for(service.process_frame(EndFrame(), FrameDirection.DOWNSTREAM), timeout=0.5)
    assert texts == ["Hello"]
    await asyncio.wait_for(close_started.wait(), timeout=0.5)
    assert ws.closed is False
    allow_close.set()
    assert await supervisor.drain(timeout_seconds=1.0) == 0
    assert ws.closed is True
    await service.cleanup()

    # 2. Failed close_stream does not hang for the 15s final timeout
    broken_ws = SlowCloseWs(fail_close_stream=True)
    service2 = SmallestRealtimeSTTService(api_key="test-key", aiohttp_session=FakeSession(broken_ws))
    await _setup_processor(service2)
    supervisor2 = AsyncTaskSupervisor(owner="test2")
    service2.prepare_for_dictation(cleanup_tasks=supervisor2)
    service2.push_frame = capture  # type: ignore[method-assign]
    await service2.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    await asyncio.wait_for(service2.process_frame(EndFrame(), FrameDirection.DOWNSTREAM), timeout=0.5)
    assert await supervisor2.drain(timeout_seconds=1.0) == 0
    assert broken_ws.closed is True
    await service2.cleanup()


@pytest.mark.asyncio
async def test_gemini_and_meta_realtime_detach_close_handshake():
    allow_close = asyncio.Event()
    close_started = asyncio.Event()

    class SlowGeminiWs:
        def __init__(self) -> None:
            self.closed = False
            self._queue: asyncio.Queue[aiohttp.WSMessage] = asyncio.Queue()

        async def send_str(self, raw: str) -> None:
            payload = json.loads(raw)
            if "setup" in payload:
                await self._queue.put(
                    aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps({"setupComplete": {}}), None)
                )
            elif payload == {"realtimeInput": {"audioStreamEnd": True}}:
                await self._queue.put(
                    aiohttp.WSMessage(
                        aiohttp.WSMsgType.TEXT,
                        json.dumps(
                            {"serverContent": {"inputTranscription": {"text": "Gemini text", "finished": True}}}
                        ),
                        None,
                    )
                )

        async def close(self) -> None:
            close_started.set()
            await allow_close.wait()
            self.closed = True

        def __aiter__(self):
            return self

        async def __anext__(self) -> aiohttp.WSMessage:
            return await self._queue.get()

    class FakeSession:
        def __init__(self, ws) -> None:
            self._ws = ws

        async def ws_connect(self, *_args, **_kwargs):
            return self._ws

    ws = SlowGeminiWs()
    gemini = GeminiTranscribeLiveSTTService(
        api_key="test-key",
        aiohttp_session=FakeSession(ws),
        final_quiet_seconds=0.01,
    )
    await _setup_processor(gemini)
    supervisor = AsyncTaskSupervisor(owner="test")
    gemini.prepare_for_dictation(cleanup_tasks=supervisor)
    texts: list[str] = []

    async def capture(frame, _direction=FrameDirection.DOWNSTREAM) -> None:
        if isinstance(frame, TranscriptionFrame):
            texts.append(frame.text)

    gemini.push_frame = capture  # type: ignore[method-assign]
    await gemini.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
    await gemini.process_frame(
        AudioRawFrame(audio=b"\x00" * 3200, sample_rate=16000, num_channels=1),
        FrameDirection.DOWNSTREAM,
    )
    await asyncio.wait_for(gemini.process_frame(EndFrame(), FrameDirection.DOWNSTREAM), timeout=0.5)
    assert texts == ["Gemini text"]
    await asyncio.wait_for(close_started.wait(), timeout=0.5)
    assert ws.closed is False
    allow_close.set()
    assert await supervisor.drain(timeout_seconds=1.0) == 0
    assert ws.closed is True
    await gemini.cleanup()

    # Meta realtime cancel also detaches ws.close()
    meta_allow = asyncio.Event()
    meta_started = asyncio.Event()

    class SlowMetaWs:
        def __init__(self) -> None:
            self.closed = False

        async def close(self) -> None:
            meta_started.set()
            await meta_allow.wait()
            self.closed = True

    meta_ws = SlowMetaWs()
    meta = MetaRealtimeSTTService(session=FakeSession(meta_ws), api_key="test-key")
    meta._ws = meta_ws  # type: ignore[assignment]
    meta_sup = AsyncTaskSupervisor(owner="meta")
    meta.prepare_for_dictation(cleanup_tasks=meta_sup)
    await asyncio.wait_for(meta._close(finalize=False, direction=FrameDirection.DOWNSTREAM), timeout=0.5)
    await asyncio.wait_for(meta_started.wait(), timeout=0.5)
    assert meta_ws.closed is False
    meta_allow.set()
    assert await meta_sup.drain(timeout_seconds=1.0) == 0
    assert meta_ws.closed is True


@pytest.mark.asyncio
async def test_pipecat_factory_streaming_services_detach_websocket_close(monkeypatch):
    from src.config import Config

    monkeypatch.setattr(Config, "get_api_key", classmethod(lambda cls, _svc: "test-key"))

    class SlowWs:
        def __init__(self, started: asyncio.Event, allow: asyncio.Event) -> None:
            self._started = started
            self._allow = allow
            self.closed = False

        async def close(self) -> None:
            self._started.set()
            await self._allow.wait()
            self.closed = True

    for service_name in ("openai", "elevenlabs", "gladia", "assemblyai_realtime"):
        pipeline = ScriberPipeline(service_name=service_name)
        service = pipeline._create_stt_service(session=None)  # type: ignore[arg-type]
        allow_close = asyncio.Event()
        close_started = asyncio.Event()
        slow_ws = SlowWs(close_started, allow_close)
        service._websocket = slow_ws
        supervisor = AsyncTaskSupervisor(owner=service_name)
        service.prepare_for_dictation(cleanup_tasks=supervisor)
        await asyncio.wait_for(service._disconnect_websocket(), timeout=0.5)
        assert service._websocket is None
        await asyncio.wait_for(close_started.wait(), timeout=0.5)
        assert slow_ws.closed is False
        allow_close.set()
        assert await supervisor.drain(timeout_seconds=1.0) == 0
        assert slow_ws.closed is True

    # Deepgram detaches CloseStream + connection-task cancellation and drops late messages
    dg_pipeline = ScriberPipeline(service_name="deepgram")
    dg_service = dg_pipeline._create_stt_service(session=None)  # type: ignore[arg-type]
    allow_close = asyncio.Event()
    close_started = asyncio.Event()
    close_stream_sent = False

    class FakeDeepgramConn:
        async def send_close_stream(self, _msg) -> None:
            nonlocal close_stream_sent
            close_started.set()
            await allow_close.wait()
            close_stream_sent = True

    async def hanging_connection_handler() -> None:
        await asyncio.sleep(60)

    conn_task = asyncio.create_task(hanging_connection_handler())
    dg_service._connection = FakeDeepgramConn()
    dg_service._connection_task = conn_task
    dg_sup = AsyncTaskSupervisor(owner="deepgram")
    dg_service.prepare_for_dictation(cleanup_tasks=dg_sup)
    await asyncio.wait_for(dg_service._disconnect(), timeout=0.5)
    assert dg_service._connection is None
    assert dg_service._connection_task is None
    assert dg_service._scriber_disconnecting is True
    await asyncio.wait_for(close_started.wait(), timeout=0.5)
    assert close_stream_sent is False
    allow_close.set()
    assert await dg_sup.drain(timeout_seconds=1.0) == 0
    assert close_stream_sent is True
    assert conn_task.cancelled() or conn_task.done()
