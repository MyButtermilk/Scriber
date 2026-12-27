"""Issue #47 coverage through controller-owned production Gemini pipelines.

Only the native microphone, provider WebSocket and OS paste are replaced. The
ScriberPipeline, Pipecat worker, Gemini adapter, transcription callbacks,
TextInjector and controller's deferred injection path remain production code.
"""

import asyncio
import json
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import pytest_asyncio
import test_live_mic_continuation
from aiohttp import WSMsgType
from pipecat.frames.frames import InputAudioRawFrame, StartFrame
from pipecat.processors.frame_processor import FrameProcessor

import src.injector as injector_module
import src.pipeline as pipeline_module
from src import web_api
from src.config import Config
from src.pipeline import ScriberPipeline
from src.runtime.dictation_target import DictationTarget
from src.runtime.office_text_insert import OfficeInsertOutcome

# Explicit fixture binding also works when a single case from the other
# module is pre-collected alongside this file.
continuation = test_live_mic_continuation.continuation


class _Socket:
    def __init__(self):
        self.closed = False
        self.incoming = asyncio.Queue()
        self.setup_sent = asyncio.Event()
        self.audio_sent = asyncio.Event()
        self.closed_event = asyncio.Event()
        self.on_end = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.incoming.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def emit(self, content):
        await self.incoming.put(SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(content)))

    async def send_str(self, value):
        message = json.loads(value)
        if "setup" in message:
            await self.emit({"setupComplete": {}})
            self.setup_sent.set()
        if message.get("realtimeInput", {}).get("audio"):
            self.audio_sent.set()
        if message.get("realtimeInput", {}).get("audioStreamEnd") and self.on_end is not None:
            await self.on_end()

    async def close(self):
        if not self.closed:
            self.closed = True
            await self.incoming.put(None)
            self.closed_event.set()


class _Microphone(FrameProcessor):
    def __init__(self, *, on_ready=None, **_kwargs):
        super().__init__()
        self.on_ready = on_ready
        self.native_stopped = False

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame) and self.on_ready is not None:
            self.on_ready()
        await self.push_frame(frame, direction)

    async def stop(self, _frame, *, close_stream=True):
        self.native_stopped = True

    def native_audio_stop_confirmed(self):
        return self.native_stopped


@pytest_asyncio.fixture
async def live(continuation, monkeypatch):
    controller = continuation.controller
    loop = asyncio.get_running_loop()
    pipelines = []
    sockets = []
    connections = asyncio.Queue()
    pasted = []
    paste_events = defaultdict(asyncio.Event)
    observations = {}
    capture_released = {}
    insertion_reached = defaultdict(asyncio.Event)
    cleanup_gates = []

    class Session:
        closed = False

        async def ws_connect(self, *_args, **_kwargs):
            socket = _Socket()
            sockets.append(socket)
            await connections.put(socket)
            return socket

    @asynccontextmanager
    async def provider_session(_self):
        yield Session()

    def paste(text, **_kwargs):
        # This is the OS boundary only. Production TextInjector still decides
        # whether/when to paste and invokes its own success callback.
        normalized = text.strip()
        pasted.append(normalized)
        loop.call_soon_threadsafe(paste_events[normalized].set)
        return True

    def factory(**kwargs):
        received = defaultdict(asyncio.Event)
        released = asyncio.Event()
        original_transcription = kwargs["on_transcription"]
        original_capture_stopped = kwargs["on_capture_stopped"]

        def observe_transcription(text, is_final):
            original_transcription(text, is_final)
            received[text, is_final].set()

        async def observe_capture_stopped():
            await original_capture_stopped()
            released.set()

        kwargs["on_transcription"] = observe_transcription
        kwargs["on_capture_stopped"] = observe_capture_stopped
        pipeline = ScriberPipeline(**kwargs)
        pipelines.append(pipeline)
        observations[pipeline] = received
        capture_released[pipeline] = released
        return pipeline

    class ObservedPredecessors(dict):
        def get(self, key, default=None):
            value = super().get(key, default)
            insertion_reached[key].set()
            return value

    monkeypatch.setattr(controller, "_select_available_provider", lambda: "gemini_realtime")
    monkeypatch.setattr(web_api, "ScriberPipeline", factory)
    monkeypatch.setattr(pipeline_module, "MicrophoneInput", _Microphone)
    monkeypatch.setattr(ScriberPipeline, "_provider_session", provider_session)
    monkeypatch.setattr(pipeline_module, "_resolve_live_mic_capture_device", lambda _manager: (None, False))
    monkeypatch.setattr(Config, "GOOGLE_API_KEY", "test-only")
    monkeypatch.setattr(Config, "MIC_AUTO_STOP_ENABLED", False)
    monkeypatch.setattr(Config, "SEGMENT_SPEECH_WITH_VAD", False)
    monkeypatch.setattr(Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(Config, "INJECT_METHOD", "paste")
    monkeypatch.setattr(Config, "INJECT_TARGET_TITLE", "")
    monkeypatch.setenv("SCRIBER_GEMINI_LIVE_FINAL_TIMEOUT_SECONDS", "15")
    monkeypatch.setenv("SCRIBER_GEMINI_LIVE_FINAL_QUIET_SECONDS", "0.1")
    monkeypatch.setattr(injector_module, "HAS_GUI", True)
    target = DictationTarget(321, 134_567_890_123_456_789, 66325)
    focus = SimpleNamespace(target=target)
    monkeypatch.setattr("src.runtime.dictation_target.capture_dictation_target", lambda: focus.target)
    monkeypatch.setattr(controller, "_notify_dictation_insertion_skipped", lambda _reason: None, raising=False)
    monkeypatch.setattr(injector_module, "_paste_text", paste)
    monkeypatch.setattr(injector_module, "try_insert_office_text", lambda *_a, **_k: OfficeInsertOutcome.UNAVAILABLE)
    # Undo the shared fixture's high-level insertion mock: deferred successors
    # must reach the same production OS boundary as the first live pipeline.
    monkeypatch.setattr(
        controller,
        "_inject_live_transcript_text",
        web_api.ScriberWebController._inject_live_transcript_text.__get__(controller),
    )
    controller._live_mic_injection_predecessors = ObservedPredecessors(controller._live_mic_injection_predecessors)

    async def start(*, post_process=False):
        await controller.start_listening(dictation_target=focus.target, post_process=post_process)
        pipeline = controller._pipeline
        record = controller._current
        socket = await asyncio.wait_for(connections.get(), 5.0)
        await asyncio.wait_for(socket.setup_sent.wait(), 5.0)
        await pipeline.task.queue_frame(InputAudioRawFrame(audio=bytes(3200), sample_rate=16_000, num_channels=1))
        return pipeline, record, socket

    async def emit(pipeline, socket, text, *, final=True):
        key = "inputTranscription" if final else "interimInputTranscription"
        await socket.emit({"serverContent": {key: {"text": text}}})
        await asyncio.wait_for(observations[pipeline][text, final].wait(), 5.0)

    def stop():
        outcome = controller.request_live_mic_stop(
            expected_session_id=controller._session_id, dictation_target=focus.target
        )
        assert outcome.payload["stopScheduled"]
        task = controller._background_stop_task
        assert task is not None
        continuation.stop_tasks.append(task)
        return task

    harness = SimpleNamespace(
        controller=controller,
        focus=focus,
        start=start,
        stop=stop,
        emit=emit,
        pasted=pasted,
        paste_events=paste_events,
        capture_released=capture_released,
        insertion_reached=insertion_reached,
        cleanup_gates=cleanup_gates,
    )
    try:
        yield harness
    finally:
        for gate in cleanup_gates:
            gate.set()
        for pipeline in pipelines:
            if pipeline.task is not None and not pipeline.task.has_finished():
                await pipeline.task.cancel(reason="Gemini continuation test cleanup")
        if continuation.stop_tasks:
            await asyncio.wait_for(asyncio.gather(*continuation.stop_tasks, return_exceptions=True), 5)
        for socket in sockets:
            await socket.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("focus_changed", [False, True])
async def test_real_pipeline_keeps_late_predecessor_final_ahead_of_ready_successor(live, focus_changed):
    first, first_record, first_socket = await live.start()
    await live.emit(first, first_socket, "Erster Absatz.")
    await live.emit(first, first_socket, "Offen A", final=False)
    assert live.pasted == []

    async def ambiguous_end():
        # A provider still resolving an interim must not hold up the text
        # already finalized when the user chose the destination.
        await asyncio.wait_for(live.paste_events["Erster Absatz."].wait(), 5.0)
        await first_socket.emit(
            {
                "serverContent": {
                    "interimInputTranscription": {"text": "Offen A erweitert"},
                    "inputTranscription": {"text": "Weiterer Satz im ersten Absatz."},
                    "generationComplete": True,
                }
            }
        )

    first_socket.on_end = ambiguous_end
    live.focus.target = DictationTarget(455, 134_567_890_123_456_799, 77242, 998)
    first_stop = live.stop()
    assert first.injection_target_guard.target == live.focus.target
    await asyncio.wait_for(live.capture_released[first].wait(), 5.0)
    await asyncio.wait_for(live.paste_events["Weiterer Satz im ersten Absatz."].wait(), 5.0)

    if focus_changed:
        live.focus.target = DictationTarget(321, 134_567_890_123_456_789, 66326)
    second, second_record, second_socket = await live.start()
    await live.emit(second, second_socket, "Zweiter Absatz.")
    second_stop = live.stop()
    await asyncio.wait_for(live.insertion_reached[second_record.id].wait(), 5.0)

    assert live.pasted == ["Erster Absatz.", "Weiterer Satz im ersten Absatz."]
    assert not first_socket.closed
    assert not second_stop.done()
    await live.emit(first, first_socket, "Spaeter finalisierter Nachsatz.")
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5)
    assert live.pasted == [
        "Erster Absatz.",
        "Weiterer Satz im ersten Absatz.",
        *([] if focus_changed else ["Spaeter finalisierter Nachsatz."]),
        "Zweiter Absatz.",
    ]
    notices = [
        call.args[0]
        for call in live.controller.broadcast.await_args_list
        if call.args[0].get("type") == "dictation_insertion_skipped"
    ]
    assert notices == (
        [{"type": "dictation_insertion_skipped", "transcriptId": first_record.id, "reason": "insertion_unconfirmed"}]
        if focus_changed
        else []
    )
    assert "Spaeter finalisierter Nachsatz." in first_record.content_text()
    assert second_record.content_text() == "Zweiter Absatz."
    assert first_socket.closed and second_socket.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("expected_reason", [None, "target_changed", "target_unavailable"])
async def test_polishing_never_adopts_later_window_and_notice_follows_durable_history(
    live, monkeypatch, expected_reason
):
    controller = live.controller
    web_api.db.init_database()  # The continuation fixture binds a new temporary DB before controller construction.
    monkeypatch.setattr(
        controller,
        "_save_transcript_to_db_async",
        web_api.ScriberWebController._save_transcript_to_db_async.__get__(controller),
    )
    notices = []
    working = asyncio.Event()
    finish = asyncio.Event()
    live.cleanup_gates.append(finish)

    async def polish(text, **_kwargs):
        assert text == "Entwurf."
        working.set()
        await finish.wait()
        return "Fertiger Text."

    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    monkeypatch.setattr(controller, "_notify_dictation_insertion_skipped", notices.append)
    if expected_reason == "target_unavailable":
        live.focus.target = None  # Recorder or tray click.
    pipeline, record, socket = await live.start(post_process=True)
    await live.emit(pipeline, socket, "Entwurf.")
    stop = live.stop()
    await asyncio.wait_for(working.wait(), 5.0)
    if expected_reason:
        live.focus.target = DictationTarget(999, 134_567_890_123_456_790, 66326)
    finish.set()
    await asyncio.wait_for(stop, 5)
    assert live.pasted == ([] if expected_reason else ["Fertiger Text."])
    assert notices == ([expected_reason] if expected_reason else [])
    saved = web_api.db.get_transcript(record.id)
    assert saved["content"] == "Fertiger Text."
    assert record in controller._history
    events = [call.args[0] for call in controller.broadcast.await_args_list]
    if expected_reason:
        notice = {"type": "dictation_insertion_skipped", "transcriptId": record.id, "reason": expected_reason}
        assert events.count(notice) == 1
        assert next(i for i, event in enumerate(events) if event["type"] == "session_finished") < events.index(notice)
    else:
        assert not any(event["type"] == "dictation_insertion_skipped" for event in events)
    for public in (events, saved, controller.get_state()):
        assert "dictationTarget" not in repr(public)
        assert "134567890123456789" not in repr(public)


@pytest.mark.asyncio
async def test_final_text_can_arrive_while_the_audio_lease_still_blocks_a_new_dictation(live, monkeypatch):
    controller = live.controller
    owner = web_api._audio_admission_owner(controller)
    release = owner.store.release
    writing = asyncio.Event()
    commit = threading.Event()
    loop = asyncio.get_running_loop()
    attempts = []

    def blocked_release(claim):
        attempts.append(claim.owner_id)
        loop.call_soon_threadsafe(writing.set)
        assert commit.wait(15)
        return release(claim)

    monkeypatch.setattr(owner.store, "release", blocked_release)
    monkeypatch.setattr(
        controller,
        "_save_transcript_to_db_async",
        web_api.ScriberWebController._save_transcript_to_db_async.__get__(controller),
    )
    first, record, socket = await live.start()
    await asyncio.wait_for(socket.audio_sent.wait(), 5)
    await live.emit(first, socket, "Offen", final=False)

    async def last_words():
        await socket.emit({"serverContent": {"inputTranscription": {"text": "Letzte Worte."}}})

    socket.on_end = last_words
    stop = live.stop()
    try:
        await asyncio.wait_for(writing.wait(), 5)
        await asyncio.wait_for(live.paste_events["Letzte Worte."].wait(), 5)
        assert controller._is_stopping and owner.current.owner_id == record.id
        assert not live.capture_released[first].is_set()
        repeat = controller.request_live_mic_stop(expected_session_id=record.id)
        assert repeat.payload["alreadyFinalizing"] and not repeat.payload["stopScheduled"]
        stop.cancel()
        await asyncio.sleep(0)
        stop.cancel()
        successor = asyncio.create_task(live.start())
        await asyncio.sleep(0)
        assert not stop.done() and not successor.done()
        assert not controller._is_listening and controller._session_id == record.id
    finally:
        commit.set()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(stop, 5)
    second, second_record, second_socket = await asyncio.wait_for(successor, 5)
    assert web_api.db.get_transcript(record.id)["content"] == "Letzte Worte."
    assert attempts == [record.id]
    assert controller.request_live_mic_stop(expected_session_id=record.id).status == 409
    assert owner.current.owner_id == second_record.id
    await asyncio.wait_for(second_socket.audio_sent.wait(), 5)
    await live.emit(second, second_socket, "Danach.")
    await asyncio.wait_for(live.stop(), 5)
    assert attempts == [record.id, second_record.id]
    assert live.pasted == ["Letzte Worte.", "Danach."]


@pytest.mark.asyncio
async def test_complete_text_should_not_wait_for_predecessor_persistence(live, monkeypatch):
    first, first_record, first_socket = await live.start()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    live.cleanup_gates.append(release_cleanup)

    async def save(record):
        if record.id == first_record.id:
            cleanup_started.set()
            await release_cleanup.wait()

    monkeypatch.setattr(live.controller, "_save_transcript_to_db_async", save)
    await live.emit(first, first_socket, "Erster Absatz.")
    assert live.pasted == []
    first_stop = live.stop()
    await asyncio.wait_for(live.paste_events["Erster Absatz."].wait(), 5.0)
    await asyncio.wait_for(cleanup_started.wait(), 5.0)
    assert first_socket.closed

    second, second_record, second_socket = await live.start()
    await live.emit(second, second_socket, "Zweiter Absatz.")
    second_stop = live.stop()
    await asyncio.wait_for(live.insertion_reached[second_record.id].wait(), 5.0)
    assert second_socket.closed
    try:
        await asyncio.wait_for(live.paste_events["Zweiter Absatz."].wait(), 5.0)
        assert not release_cleanup.is_set()
        assert not first_stop.done()
    finally:
        release_cleanup.set()
        await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5)


@pytest.mark.asyncio
async def test_failed_middle_session_cannot_release_successor_ahead_of_first(continuation):
    first, _ = await continuation.start("First.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, _ = await continuation.start("Unsuccessful middle.")
    second.failure = RuntimeError("controlled provider failure")
    second_stop = continuation.stop()
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)
    second.provider_gate.set()
    await asyncio.wait_for(second_stop, 5.0)

    # B has finished and left the finalizer map, but still owes A's ordering.
    third, _ = await continuation.start("Third.")
    third_stop = continuation.stop()
    await asyncio.wait_for(third.capture_stopped.wait(), 5.0)
    third.provider_gate.set()
    await asyncio.wait_for(third.provider_completed.wait(), 5.0)
    assert continuation.injected == []
    assert not third_stop.done()
    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(first_stop, third_stop), 5.0)
    assert continuation.injected == ["First.", "Third."]
    assert not continuation.controller._live_mic_insertion_done
