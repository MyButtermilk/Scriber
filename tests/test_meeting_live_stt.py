from __future__ import annotations

import asyncio
import io
import json
import threading
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace

import pytest

from src.meeting_live_stt import MeetingLiveTranscriber, SonioxMeetingStream
from src.runtime.audio_frame_pipe import AudioFrameHeader, encode_audio_frame
from src.soniox_region import soniox_realtime_websocket_url

_CLOSED = object()


class FakeWebSocket:
    def __init__(self, *, fail_binary_once: bool = False):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.sent = []
        self.closed = False
        self.fail_binary_once = fail_binary_once

    async def send(self, value):
        if isinstance(value, str) and value:
            assert "api_key" not in json.loads(value)
        if isinstance(value, bytes) and self.fail_binary_once:
            self.fail_binary_once = False
            raise ConnectionError("synthetic network loss")
        self.sent.append(value)
        if value == "":
            await self.incoming.put(json.dumps({"tokens": [], "finished": True}))

    async def close(self):
        if not self.closed:
            self.closed = True
            await self.incoming.put(_CLOSED)

    async def push(self, payload: dict):
        await self.incoming.put(json.dumps(payload))

    async def disconnect(self):
        await self.incoming.put(ConnectionError("synthetic receive loss"))

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.incoming.get()
        if value is _CLOSED:
            raise StopAsyncIteration
        if isinstance(value, BaseException):
            raise value
        return value


class GatedFirstAudioWebSocket(FakeWebSocket):
    def __init__(self):
        super().__init__()
        self.first_audio_started = asyncio.Event()
        self.release_first_audio = asyncio.Event()
        self._gated = False

    async def send(self, value):
        if isinstance(value, bytes) and not self._gated:
            self._gated = True
            self.first_audio_started.set()
            await self.release_first_audio.wait()
        await super().send(value)


async def _eventually(predicate, *, timeout: float = 1.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def _append(items, value):
    items.append(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("region", ["us", "eu"])
async def test_soniox_meeting_stream_uses_selected_realtime_region(region):
    url = soniox_realtime_websocket_url(region)
    websocket = FakeWebSocket()
    connected_urls = []

    async def connect(url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        connected_urls.append(url)
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-eu",
        source="microphone",
        api_key="secret",
        model="stt-rt-v5",
        language="de",
        diarization=False,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        realtime_url=url,
    )

    await stream.start()
    await stream.stop()

    assert connected_urls == [url]
    assert "secret" not in websocket.sent[0]


@pytest.mark.asyncio
async def test_meeting_live_transcriber_enables_diarization_for_both_tracks():
    transcriber = MeetingLiveTranscriber(
        meeting_id="meeting-shared-microphone",
        api_key="secret",
        model="stt-rt-v5",
        language="de",
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
    )

    assert transcriber.streams["microphone"].diarization is True
    assert transcriber.streams["system"].diarization is True


@pytest.mark.asyncio
async def test_soniox_microphone_stream_preserves_additional_room_speakers():
    websocket = FakeWebSocket()
    segments = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-shared-microphone",
        source="microphone",
        api_key="secret",
        model="stt-rt-v5",
        language="de",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        session_id="session-shared-mic",
    )
    await stream.start()
    await websocket.push(
        {
            "tokens": [
                {"text": "Hallo.", "is_final": True, "start_ms": 0, "end_ms": 300, "speaker": "a"},
                {"text": "Guten Tag.", "is_final": True, "start_ms": 400, "end_ms": 800, "speaker": "b"},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: len([segment for segment in segments if segment.is_final]) == 2)
    await stream.stop()

    finals = [segment for segment in segments if segment.is_final]
    assert [segment.speaker_label for segment in finals] == ["You", "Speaker 2"]


class FakeTurnState:
    def __init__(self, name: str):
        self.name = name


class FakeTurnMetrics:
    probability = 0.42
    e2e_processing_time_ms = 12.5


class FakeSmartTurn:
    def __init__(self, states: list[str]):
        self.states = list(states)
        self.audio = []
        self.clear_count = 0

    def append_audio(self, pcm: bytes, is_speech: bool):
        self.audio.append((pcm, is_speech))

    async def analyze_end_of_turn(self):
        return FakeTurnState(self.states.pop(0)), FakeTurnMetrics()

    def clear(self):
        self.clear_count += 1


@pytest.mark.asyncio
async def test_soniox_meeting_stream_uses_stable_upserts_and_persists_final_turn():
    websocket = FakeWebSocket()
    segments = []
    gaps = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-1",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append(gaps, (source, reason)),
        connect_factory=connect,
        session_id="session-1",
        timeline_offset_ms=1_000,
    )
    await stream.start()
    stream.enqueue(b"\0\0" * 160)
    await websocket.push(
        {"tokens": [{"text": "Hello", "is_final": False, "start_ms": 100, "end_ms": 300, "speaker": "1"}]}
    )
    await websocket.push(
        {
            "tokens": [
                {"text": "Hello", "is_final": True, "start_ms": 100, "end_ms": 300, "speaker": "1"},
                {"text": " world", "is_final": True, "start_ms": 300, "end_ms": 500, "speaker": "1"},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: any(segment.is_final for segment in segments))
    await stream.stop()

    config = json.loads(websocket.sent[0])
    assert config["model"] == "stt-rt-v5"
    assert config["enable_speaker_diarization"] is True
    assert "api_key" not in config
    assert any(value == b"\0\0" * 160 for value in websocket.sent)
    interim = next(segment for segment in segments if not segment.is_final)
    final = next(segment for segment in segments if segment.is_final)
    assert interim.id == final.id == "live-system-session--0"
    assert final.text == "Hello world"
    assert final.speaker_label == "Speaker 1"
    assert (final.start_ms, final.end_ms) == (1_100, 1_500)
    assert gaps == []


@pytest.mark.asyncio
async def test_soniox_meeting_stream_preserves_each_contiguous_speaker_run():
    websocket = FakeWebSocket()
    segments = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-speaker-runs",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        session_id="speaker-session",
    )
    await stream.start()
    await websocket.push(
        {
            "tokens": [
                {"text": "Alice", "is_final": True, "start_ms": 0, "end_ms": 100, "speaker": "0"},
                {"text": " and", "is_final": True, "start_ms": 100, "end_ms": 200, "speaker": "1"},
                {"text": " Alice", "is_final": True, "start_ms": 200, "end_ms": 300, "speaker": "0"},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: len([item for item in segments if item.is_final]) == 3)
    await stream.stop()

    final = [item for item in segments if item.is_final]
    assert [(item.text, item.speaker_label) for item in final] == [
        ("Alice", "Speaker 1"),
        ("and", "Speaker 2"),
        ("Alice", "Speaker 1"),
    ]
    assert [item.id for item in final] == [
        "live-system-speaker--0",
        "live-system-speaker--0-r1",
        "live-system-speaker--0-r2",
    ]
    assert [(item.start_ms, item.end_ms) for item in final] == [
        (0, 100),
        (100, 200),
        (200, 300),
    ]


@pytest.mark.asyncio
async def test_soniox_meeting_stream_keeps_stable_id_with_leading_speakerless_token():
    websocket = FakeWebSocket()
    segments = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-leading-speakerless",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        session_id="leading-session",
    )
    await stream.start()
    await websocket.push(
        {
            "tokens": [
                {"text": "Hello", "is_final": False, "start_ms": 10, "end_ms": 100},
            ]
        }
    )
    await websocket.push(
        {
            "tokens": [
                {
                    "text": " ",
                    "is_final": True,
                    "start_ms": 0,
                    "end_ms": 10,
                    "speaker": "ignored-whitespace-speaker",
                },
                {"text": "Hello", "is_final": True, "start_ms": 10, "end_ms": 100, "speaker": "0"},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: any(item.is_final for item in segments))
    await stream.stop()

    interim = next(item for item in segments if not item.is_final)
    final = next(item for item in segments if item.is_final)
    assert interim.id == final.id == "live-system-leading--0"
    assert final.text == "Hello"
    assert final.speaker_label == "Speaker 1"
    assert not any(item.id == "live-system-leading--0-r1" for item in segments)


@pytest.mark.asyncio
@pytest.mark.parametrize("start_ms", [None, 42_001])
async def test_soniox_meeting_stream_reconnects_after_send_failure_and_marks_one_gap(start_ms):
    first = FakeWebSocket(fail_binary_once=True)
    second = FakeWebSocket()
    sockets = [first, second]
    segments = []
    gaps = []
    statuses = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return sockets.pop(0)

    stream = SonioxMeetingStream(
        meeting_id="meeting-2",
        source="microphone",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=False,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append(gaps, (source, reason)),
        on_status=lambda source, status, count: _append(statuses, (source, status, count)),
        connect_factory=connect,
        reconnect_initial_delay_s=0.01,
        reconnect_max_delay_s=0.02,
    )
    await stream.start()
    stream.enqueue(b"\0\0" * 160, start_ms)
    await _eventually(lambda: len(second.sent) >= 1)
    stream.enqueue(b"\0\0" * 160, None if start_ms is None else start_ms + 10)
    await asyncio.wait_for(stream.queue.join(), timeout=1.0)
    await second.push(
        {
            "tokens": [
                {"text": "Recovered", "is_final": True, "start_ms": 0, "end_ms": 10},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: any(segment.is_final for segment in segments))
    await stream.stop()

    assert gaps == [("microphone", "live_stt_reconnect")]
    assert stream.reconnect_count == 1
    assert stream.reconnect_attempts == 1
    assert statuses == [
        ("microphone", "reconnecting", 1),
        ("microphone", "recovered", 1),
    ]
    assert segments[-1].text == "Recovered"
    assert segments[-1].speaker_label == "You"
    expected = (start_ms or 0) + 10
    assert (segments[-1].start_ms, segments[-1].end_ms) == (expected, expected + 10)


@pytest.mark.asyncio
@pytest.mark.parametrize("region", ["us", "eu"])
async def test_soniox_meeting_stream_retries_connect_without_duplicate_gap_markers(region):
    first = FakeWebSocket()
    recovered = FakeWebSocket()
    attempts = 0
    gaps = []
    url = soniox_realtime_websocket_url(region)

    async def connect(_url, **kwargs):
        assert _url == url
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return first
        if attempts < 4:
            raise OSError("provider unavailable")
        return recovered

    stream = SonioxMeetingStream(
        meeting_id="meeting-3",
        realtime_url=url,
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="auto",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append(gaps, (source, reason)),
        connect_factory=connect,
        reconnect_initial_delay_s=0.01,
        reconnect_max_delay_s=0.02,
    )
    await stream.start()
    await first.disconnect()
    await _eventually(lambda: len(recovered.sent) >= 1)
    await stream.stop()

    assert attempts == 4
    assert stream.reconnect_attempts == 3
    assert stream.reconnect_count == 1
    assert gaps == [("system", "live_stt_reconnect")]


@pytest.mark.asyncio
async def test_soniox_meeting_stream_backs_off_when_every_session_is_rejected():
    attempts = 0
    gaps = []
    statuses = []

    async def connect(_url, **_kwargs):
        nonlocal attempts
        attempts += 1
        websocket = FakeWebSocket()
        await websocket.push({"tokens": [], "error_code": 402, "error_message": "balance exhausted"})
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-rejected",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=False,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append(gaps, (source, reason)),
        on_status=lambda source, status, count: _append(statuses, (source, status, count)),
        connect_factory=connect,
        reconnect_initial_delay_s=0.05,
        reconnect_max_delay_s=0.2,
    )
    await stream.start()
    await asyncio.sleep(0.6)
    await stream.stop()

    assert 2 <= attempts <= 7
    assert gaps == [("system", "live_stt_reconnect")]
    assert statuses == [("system", "reconnecting", 1)]


@pytest.mark.asyncio
async def test_soniox_meeting_stream_reports_live_queue_backpressure_immediately_once():
    gaps = []
    statuses = []
    stream = SonioxMeetingStream(
        meeting_id="meeting-4",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append(gaps, (source, reason)),
        on_status=lambda source, status, count: _append(statuses, (source, status, count)),
        queue_frames=16,
    )

    for _ in range(40):
        stream.enqueue(b"\0\0" * 160)
    await _eventually(lambda: bool(statuses))
    await stream.stop()

    assert stream.dropped_frames == 24
    assert gaps == [("system", "live_stt_backpressure")]
    assert statuses == [("system", "degraded", 0)]


@pytest.mark.asyncio
async def test_stop_cancels_an_inflight_backpressure_callback_before_start():
    callback_started = asyncio.Event()
    callback_cancelled = asyncio.Event()
    release_callback = asyncio.Event()

    async def blocking_gap_callback(_source, _reason):
        callback_started.set()
        try:
            await release_callback.wait()
        except asyncio.CancelledError:
            callback_cancelled.set()
            raise

    stream = SonioxMeetingStream(
        meeting_id="meeting-backpressure-before-start",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=blocking_gap_callback,
        queue_frames=16,
        stop_timeout_s=0.08,
    )

    for _ in range(40):
        stream.enqueue(b"\0\0" * 160)
    await asyncio.wait_for(callback_started.wait(), timeout=5.0)
    backpressure_task = stream._backpressure_task
    assert backpressure_task is not None

    try:
        await asyncio.wait_for(stream.stop(), timeout=5.0)
        await asyncio.sleep(0)

        assert backpressure_task.done()
        assert callback_cancelled.is_set()
        assert stream._backpressure_task is None
    finally:
        release_callback.set()
        if not backpressure_task.done():
            backpressure_task.cancel()
        await asyncio.gather(backpressure_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_retries_cancellation_when_backpressure_callback_swallows_the_first_cancel():
    callback_started = asyncio.Event()
    first_cancel_swallowed = asyncio.Event()
    second_cancel_received = asyncio.Event()

    async def cancellation_resistant_gap_callback(_source, _reason):
        callback_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            first_cancel_swallowed.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            second_cancel_received.set()
            raise

    stream = SonioxMeetingStream(
        meeting_id="meeting-backpressure-repeated-cancel",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=cancellation_resistant_gap_callback,
        queue_frames=16,
        stop_timeout_s=0.2,
    )

    for _ in range(40):
        stream.enqueue(b"\0\0" * 160)
    await asyncio.wait_for(callback_started.wait(), timeout=5.0)
    backpressure_task = stream._backpressure_task
    assert backpressure_task is not None

    try:
        await asyncio.wait_for(stream.stop(), timeout=5.0)
        assert first_cancel_swallowed.is_set()
        assert second_cancel_received.is_set()
        assert backpressure_task.done()
        assert stream._backpressure_task is None
    finally:
        if not backpressure_task.done():
            backpressure_task.cancel()
        await asyncio.gather(backpressure_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_enqueue_ignores_frames_after_stream_stop():
    stream = SonioxMeetingStream(
        meeting_id="meeting-frames-after-stop",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        queue_frames=16,
        stop_timeout_s=0.08,
    )

    await stream.stop()
    for _ in range(40):
        stream.enqueue(b"\0\0" * 160)

    assert stream._backpressure_task is None
    assert stream.queue.empty()


@pytest.mark.asyncio
async def test_stop_is_bounded_when_full_preview_queue_and_websocket_send_stalls():
    websocket = GatedFirstAudioWebSocket()
    gaps = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-stop-stall",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append(gaps, (source, reason)),
        connect_factory=connect,
        queue_frames=16,
        stop_timeout_s=0.25,
    )
    await stream.start()
    supervisor = stream.supervisor_task
    stream.enqueue(b"\0\0" * 160)
    await websocket.first_audio_started.wait()
    for _ in range(16):
        stream.enqueue(b"\0\0" * 160)
    assert stream.queue.full()
    assert stream.dropped_frames == 0

    await asyncio.wait_for(stream.stop(), timeout=5.0)

    assert supervisor is not None and supervisor.done()
    assert websocket.closed is True
    assert stream.dropped_frames == 1
    assert gaps == [("system", "live_stt_backpressure")]
    assert stream.supervisor_task is None
    assert stream.send_task is None
    assert stream.receive_task is None
    assert stream.websocket is None


@pytest.mark.asyncio
async def test_stop_cleans_up_when_backpressure_callback_fails():
    websocket = GatedFirstAudioWebSocket()
    callback_attempts = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    async def fail_gap_callback(source, reason):
        callback_attempts.append((source, reason))
        raise RuntimeError("synthetic callback failure")

    stream = SonioxMeetingStream(
        meeting_id="meeting-stop-callback-failure",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=fail_gap_callback,
        connect_factory=connect,
        queue_frames=16,
        stop_timeout_s=0.25,
    )
    await stream.start()
    supervisor = stream.supervisor_task
    stream.enqueue(b"\0\0" * 160)
    await websocket.first_audio_started.wait()
    for _ in range(16):
        stream.enqueue(b"\0\0" * 160)
    assert stream.queue.full()

    await asyncio.wait_for(stream.stop(), timeout=5.0)

    assert callback_attempts == [("system", "live_stt_backpressure")]
    assert supervisor is not None and supervisor.done()
    assert websocket.closed is True
    assert stream.supervisor_task is None
    assert stream.send_task is None
    assert stream.receive_task is None
    assert stream.websocket is None


@pytest.mark.asyncio
async def test_stop_gracefully_drains_preview_and_cleans_up_websocket_tasks():
    websocket = FakeWebSocket()

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-stop-normal",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append([], segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        stop_timeout_s=0.5,
    )
    await stream.start()
    supervisor = stream.supervisor_task
    stream.enqueue(b"\0\0" * 160)
    await _eventually(lambda: any(isinstance(item, bytes) for item in websocket.sent))

    await asyncio.wait_for(stream.stop(), timeout=5.0)

    assert supervisor is not None and supervisor.done()
    assert supervisor.cancelled() is False
    assert websocket.closed is True
    assert websocket.sent[-1] == ""
    assert stream.queue.empty()
    assert stream.supervisor_task is None
    assert stream.send_task is None
    assert stream.receive_task is None
    assert stream.websocket is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "reuse_recorder", "offset_ms", "persisted_ms"),
    [
        ("start", False, None, 0),
        ("resume", False, 42_001, 42_000),
        ("resume", True, 42_001, 42_020),
        ("reconnect", True, 42_001, 42_000),
    ],
)
async def test_live_preview_starts_at_first_forwarded_frame_on_each_track(
    tmp_path, monkeypatch, operation, reuse_recorder, offset_ms, persisted_ms
):
    from src import web_api
    from src.meeting_capture import MeetingAudioRecorder
    from src.web_api_meeting_helpers import _MeetingCaptureOwnership, _start_meeting_recorder

    controller = object.__new__(web_api.ScriberWebController)
    controller._loop = asyncio.get_running_loop()
    controller._meeting_levels = web_api.MeetingLevels({})
    controller._meeting_recorders = {}
    ownership = _MeetingCaptureOwnership(failure_state="interrupted", meeting_id="test")
    sockets = []
    segments = []
    base = offset_ms or 0
    written = threading.Barrier(4, timeout=5.0)
    attached = threading.Event()

    class Pipe(io.BytesIO):
        def __init__(self, frames):
            # The pipe timestamp and packet number are deliberately unrelated to the WAV position.
            prefix = encode_audio_frame(AudioFrameHeader(2 * frames, 0, 7_000_000, frames, 1), bytes(2 * frames))
            self.boundary = len(prefix)
            super().__init__(prefix + encode_audio_frame(AudioFrameHeader(320, 1, 8_000_000, 160, 1), bytes(320)))

        def read(self, size):
            if self.tell() == self.boundary:
                written.wait()
                assert attached.wait(timeout=5.0)
            return super().read(size)

    pipes = {"microphone": Pipe(800), "mic_clean": Pipe(320), "system": Pipe(480)}
    store = SimpleNamespace(
        next_audio_chunk_sequence=lambda *_: 0,
        next_audio_offset_ms=lambda _meeting_id, source: persisted_ms if source == "system" else 0,
        prepare_audio_chunk=lambda *_args, **_kwargs: None,
        complete_audio_chunk=lambda *_args, **_kwargs: {},
    )
    controller._meeting_store = store
    recorder_factory = partial(MeetingAudioRecorder, reader_factory=lambda path, *_a, **_kw: pipes[path])
    monkeypatch.setattr(web_api, "MeetingAudioRecorder", recorder_factory)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    sources = [{"source": name, "framePipe": name, "timelineOffsetMs": base} for name in pipes]
    callbacks = _start_meeting_recorder(
        controller,
        ownership,
        {"sampleRate": 16_000},
        sources,
        operation=operation,
        recorder=recorder_factory("test", tmp_path, store) if reuse_recorder else None,
    )

    async def connect(_url, **_kwargs):
        if not sockets:
            await asyncio.to_thread(written.wait)
        sockets.append(FakeWebSocket())
        return sockets[-1]

    async def start_live(meeting, *, timeline_offsets):
        live = MeetingLiveTranscriber(
            meeting_id=meeting["id"],
            api_key="secret",
            model="stt-rt-v5",
            language="en",
            on_segment=lambda segment: _append(segments, segment),
            on_gap=lambda source, reason: _append([], (source, reason)),
            connect_factory=connect,
            timeline_offsets=timeline_offsets,
        )
        await live.start()
        return live

    controller.start_meeting_live_transcription = start_live
    try:
        assert not await callbacks.attach_preview(ownership, {"id": "test"}, stage="test", offset_ms=offset_ms)
        attached.set()
        for socket in sockets:
            await _eventually(lambda socket=socket: len(socket.sent) >= 2)
            assert socket.sent[1:] == [bytes(320)]
            token = {"text": "Hi", "start_ms": 1, "end_ms": 9}
            await socket.push({"tokens": [{**token, "is_final": False}]})
            await socket.push({"tokens": [{**token, "is_final": True}, {"text": "<end>", "is_final": True}]})
        await _eventually(lambda: sum(item.is_final for item in segments) == 2)
    finally:
        attached.set()
        stats = await asyncio.to_thread(ownership.recorder.stop)
        if ownership.live_transcriber is not None:
            await ownership.live_transcriber.stop()

    assert {name: track["audioFrames"] for name, track in stats.items()} == {
        "microphone": 960,
        "mic_clean": 480,
        "system": 640,
    }
    system_base = max(base, persisted_ms)
    for final in (False, True):
        assert {item.source: (item.start_ms, item.end_ms) for item in segments if item.is_final is final} == {
            "microphone": (base + 21, base + 29),
            "system": (system_base + 31, system_base + 39),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(("start_ms", "dropped_samples"), [(None, 160), (42_001, 160), (42_001, 2)])
async def test_live_timestamps_preserve_dropped_frame_gap(start_ms, dropped_samples):
    websocket = GatedFirstAudioWebSocket()
    segments = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-backpressure-timeline",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        queue_frames=16,
    )
    await stream.start()
    stream.enqueue(b"\0\0" * 160, start_ms)
    await websocket.first_audio_started.wait()
    for _ in range(4):
        stream.enqueue(bytes(2 * dropped_samples))
    for _ in range(16):
        stream.enqueue(b"\0\0" * 160)
    assert stream.dropped_frames == 4
    websocket.release_first_audio.set()
    await _eventually(lambda: sum(isinstance(item, bytes) for item in websocket.sent) == 17)
    await websocket.push(
        {
            "tokens": [
                {"text": "After gap", "is_final": True, "start_ms": 10, "end_ms": 30},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: any(segment.is_final for segment in segments))
    await stream.stop()

    final = next(segment for segment in segments if segment.is_final)
    before_gap = (start_ms or 0) + 10
    after_gap = before_gap + 4 * dropped_samples / 16
    assert stream._meeting_time_for_provider_ms(10, endpoint="end") == before_gap
    assert (final.start_ms, final.end_ms) == (round(after_gap), round(after_gap + 20))


@asynccontextmanager
async def _flow_controlled_preview():
    class Socket(FakeWebSocket):
        # A binary write reaches the peer before the transport drains.
        hold = True

        async def send(self, value):
            await super().send(value)
            if self.hold and isinstance(value, bytes):
                drain = asyncio.get_running_loop().create_future()
                drains.put_nowait(drain)
                await drain

    drains: asyncio.Queue[asyncio.Future[None]] = asyncio.Queue()
    segments: asyncio.Queue = asyncio.Queue()
    socket = Socket()
    replacement = FakeWebSocket()
    sockets = iter((socket, replacement))

    async def connect(_url, **kwargs):
        return next(sockets)

    stream = SonioxMeetingStream(
        meeting_id="flow-control",
        source="system",
        api_key="fixture",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=segments.put,
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        queue_frames=16,
        reconnect_initial_delay_s=0.01,
        stop_timeout_s=0.25,
    )
    await stream.start()
    try:
        async with asyncio.timeout(5):
            yield stream, socket, replacement, drains, segments
    finally:
        await stream.stop()


async def _hold_post_gap_write(stream, drains):
    """Commit 20 ms, skip 1.6 s of preview, then leave the next packet draining."""
    stream.enqueue(bytes(640), 10_400)
    (await drains.get()).set_result(None)
    stream.enqueue(bytes(640), 12_020)
    return await drains.get()


@pytest.mark.asyncio
async def test_live_preview_maps_both_sides_of_repeated_gaps_before_drain():
    async with _flow_controlled_preview() as (stream, socket, _, drains, segments):
        packet = bytes(640)  # 20 ms
        stream.enqueue(packet, 10_400)
        first = await drains.get()
        for _ in range(96):
            stream.enqueue(packet)
        assert stream.dropped_frames == 80
        await socket.push({"tokens": [{"text": "One", "start_ms": 0, "end_ms": 20}]})
        initial = await segments.get()
        assert (initial.start_ms, initial.end_ms) == (10_400, 10_420)
        assert stream._provider_audio_cursor_ms == 0
        first.set_result(None)
        second = await drains.get()
        await socket.push({"tokens": [{"text": "Two", "start_ms": 20, "end_ms": 40}]})
        interim = await segments.get()
        assert not interim.is_final
        assert (interim.start_ms, interim.end_ms) == (12_020, 12_040)
        assert stream._provider_audio_cursor_ms == 20

        # The second blocked write leaves 15 queued frames. Drop three more.
        for _ in range(4):
            stream.enqueue(packet)
        assert stream.dropped_frames == 83
        second.set_result(None)
        third = await drains.get()
        await socket.push(
            {
                "tokens": [
                    {"text": "One", "speaker": "a", "is_final": True, "start_ms": 0, "end_ms": 20},
                    {"text": " Two", "speaker": "b", "is_final": True, "start_ms": 20, "end_ms": 40},
                    {"text": " Three", "speaker": "c", "is_final": True, "start_ms": 40, "end_ms": 60},
                    {"text": "<end>", "is_final": True},
                ]
            }
        )
        final = [await segments.get() for _ in range(3)]
        assert all(item.is_final for item in final)
        assert [(item.speaker_label, item.start_ms, item.end_ms) for item in final] == [
            ("Speaker 1", 10_400, 10_420),
            ("Speaker 2", 12_020, 12_040),
            ("Speaker 3", 12_100, 12_120),
        ]
        assert stream._provider_audio_cursor_ms == 40
        socket.hold = False
        third.set_result(None)
        await stream.queue.join()
        assert stream._provider_audio_cursor_ms == (101 - stream.dropped_frames) * 20
        assert len(stream._sent_timeline_spans) == 3
        for boundary, left, right in [(20, 10_420, 12_020), (40, 12_040, 12_100)]:
            assert stream._meeting_time_for_provider_ms(boundary, endpoint="end") == left
            assert stream._meeting_time_for_provider_ms(boundary, endpoint="start") == right


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failure", "cancel"])
async def test_live_preview_receives_queued_final_as_drain_exits(outcome):
    async with _flow_controlled_preview() as (stream, socket, _, drains, segments):
        drain = await _hold_post_gap_write(stream, drains)
        # Wake the sender first. A response already on the wire can still
        # reach the receiver before the supervisor tears down this socket.
        if outcome == "failure":
            drain.set_exception(ConnectionError("drain failed"))
        else:
            drain.cancel()
        await socket.push(
            {
                "tokens": [
                    {"text": "Two", "is_final": True, "start_ms": 20, "end_ms": 40},
                    {"text": "<end>", "is_final": True},
                ]
            }
        )
        final = await segments.get()
        assert final.is_final
        assert (final.start_ms, final.end_ms) == (12_020, 12_040)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "confirmed"),
    [
        ("failure", False),
        ("failure", True),
        ("close", False),
        ("close", True),
        ("cancel", False),
        ("cancel", True),
        ("stop", False),
    ],
)
async def test_live_preview_abandoned_drain_keeps_only_received_words_and_resets_clock(outcome, confirmed):
    async with _flow_controlled_preview() as (stream, socket, replacement, drains, segments):
        closed_clocks = []

        def clock():
            return stream._provider_audio_cursor_ms, stream._meeting_time_for_provider_ms(20, endpoint="start")

        async def on_gap(_source, reason):
            closed_clocks.append((reason, clock()))

        stream.on_gap = on_gap
        drain = await _hold_post_gap_write(stream, drains)
        if confirmed:
            # No <end> yet. The interrupted-turn flush must keep this timestamp.
            await socket.push({"tokens": [{"text": "Two", "is_final": True, "start_ms": 20, "end_ms": 40}]})
            interim = await segments.get()
            assert not interim.is_final
        if outcome == "stop":
            await stream.stop()
            assert drain.cancelled() and socket.closed
            assert clock() == (20, 10_420)
            assert stream._pending_send_start_ms is None
            assert not closed_clocks and not replacement.sent
            return
        if outcome == "failure":
            drain.set_exception(ConnectionError("drain failed"))
        elif outcome == "close":
            await socket.close()
        else:
            assert stream.send_task is not None
            stream.send_task.cancel()
        if not confirmed:
            await stream.queue.join()
            assert clock() == (20, 10_420)
        await _eventually(lambda: replacement.sent)
        assert drain.done() and socket.closed
        assert stream._pending_send_start_ms is None
        assert closed_clocks == [("live_stt_reconnect", (20, 10_420))]
        if confirmed:
            final = await segments.get()
            assert final.is_final and final.id == interim.id
            assert (final.start_ms, final.end_ms) == (12_020, 12_040)
        assert segments.empty()
        assert stream._provider_audio_cursor_ms == 0
        stream.enqueue(bytes(640), 12_040)
        await stream.queue.join()
        await replacement.push({"tokens": [{"text": "Three", "start_ms": 0, "end_ms": 20}]})
        recovered = await segments.get()
        assert (recovered.start_ms, recovered.end_ms) == (12_040, 12_060)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "confirmed", "ended"),
    [
        ("failure", 2, False),
        ("close", 2, False),
        ("timeout", 2, False),
        ("timeout", 1, False),
        ("timeout", 0, False),
        ("timeout", 2, True),
        ("drain", 2, False),
    ],
)
async def test_live_preview_stop_persists_only_confirmed_speakers_once(outcome, confirmed, ended):
    async with _flow_controlled_preview() as (stream, socket, replacement, drains, segments):
        drain = await _hold_post_gap_write(stream, drains)
        tokens = [
            {"text": "First ", "speaker": "a", "start_ms": 0, "end_ms": 20, "is_final": confirmed >= 1},
            {"text": "Second", "speaker": "b", "start_ms": 20, "end_ms": 40, "is_final": confirmed == 2},
        ]
        tokens.append({"text": "<end>", "is_final": True} if ended else {"text": " guess", "is_final": False})
        await socket.push({"tokens": tokens})
        events = [await segments.get() for _ in range(2 if ended else 1)]
        if not ended:
            assert not events[0].is_final and events[0].text.endswith(" guess")

        stopping = asyncio.create_task(stream.stop())
        await stream._stop_event.wait()
        if outcome == "failure":
            drain.set_exception(ConnectionError("lost during stop"))
        elif outcome == "close":
            await socket.close()
        elif outcome == "drain":
            drain.set_result(None)
        await stopping
        await stream.stop()
        while not segments.empty():
            events.append(segments.get_nowait())
        final = [item for item in events if item.is_final]
        assert [(item.text, item.speaker_label, item.start_ms, item.end_ms) for item in final] == [
            ("First", "Speaker 1", 10_400, 10_420),
            ("Second", "Speaker 2", 12_020, 12_040),
        ][:confirmed]
        assert len({item.id for item in final}) == confirmed
        assert not stream._confirmed.pieces and not stream._speaker_runs
        assert stream._final_task is None
        assert stream._pending_send_start_ms is None
        assert socket.closed and not replacement.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_turn", [False, True])
async def test_live_preview_stop_joins_speaker_write_already_in_progress(separate_turn):
    async with _flow_controlled_preview() as (stream, socket, _, drains, _segments):
        started = asyncio.Event()
        release = asyncio.Event()
        writes = []
        completed = []

        async def persist(item):
            assert item.is_final
            writes.append(item.text)
            started.set()
            await release.wait()
            completed.append((item.text, item.start_ms, item.end_ms))

        stream.on_segment = persist
        drain = await _hold_post_gap_write(stream, drains)
        tokens = [
            {"text": "First ", "is_final": True, "speaker": "a", "start_ms": 0, "end_ms": 20},
            {"text": "Second", "is_final": True, "speaker": "b", "start_ms": 20, "end_ms": 40},
        ]
        tokens.insert(1 if separate_turn else 2, {"text": "<end>", "is_final": True})
        await socket.push({"tokens": tokens})
        await started.wait()
        receiver = stream.receive_task
        assert receiver is not None
        stopping = asyncio.create_task(stream.stop())
        try:
            await asyncio.gather(receiver, return_exceptions=True)
            assert drain.cancelled()
        finally:
            release.set()
            await stopping
        assert writes == ["First", "Second"]
        assert completed == [("First", 10_400, 10_420), ("Second", 12_020, 12_040)]


@pytest.mark.asyncio
async def test_live_preview_overlapping_stops_share_one_confirmed_write():
    async with _flow_controlled_preview() as (stream, socket, _, drains, segments):
        writing = asyncio.Event()
        release = asyncio.Event()
        writes = []

        async def persist(item):
            if not item.is_final:
                await segments.put(item)
                return
            writes.append(item.text)
            writing.set()
            await release.wait()

        stream.on_segment = persist
        stream.enqueue(bytes(640), 12_020)
        await drains.get()
        await socket.push({"tokens": [{"text": "Once", "is_final": True}]})
        await segments.get()
        stops = [asyncio.create_task(stream.stop(), eager_start=True) for _ in range(2)]
        try:
            await socket.close()
            await writing.wait()
        finally:
            release.set()
            await asyncio.gather(*stops)
        assert writes == ["Once"]


@pytest.mark.asyncio
async def test_live_preview_stop_bounds_a_stalled_confirmed_write():
    async with _flow_controlled_preview() as (stream, socket, _, drains, segments):
        cancelled = asyncio.Event()
        writes = []

        async def persist(item):
            if not item.is_final:
                await segments.put(item)
                return
            writes.append(item.text)
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        stream.on_segment = persist
        stream.enqueue(bytes(640), 12_020)
        await drains.get()
        await socket.push({"tokens": [{"text": "Saved", "is_final": True}, {"text": " guess"}]})
        await segments.get()
        await asyncio.wait_for(stream.stop(), timeout=1.0)
        await asyncio.sleep(0)
        assert writes == ["Saved"]
        assert cancelled.is_set()
        assert socket.closed and stream.supervisor_task is None


@pytest.mark.asyncio
async def test_soniox_meeting_stream_reports_redacted_interim_latency_snapshot():
    websocket = FakeWebSocket()
    segments = []

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-latency",
        source="system",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
    )
    await stream.start()
    for _ in range(100):
        stream.enqueue(b"\0\0" * 160)
    await websocket.push({"tokens": [{"text": "Measured", "is_final": False, "start_ms": 0, "end_ms": 100}]})
    await _eventually(lambda: bool(segments))
    snapshot = stream.snapshot()
    await stream.stop()

    assert snapshot["interimLatencySampleCount"] == 1
    assert snapshot["interimLatencyP95Ms"] == 900
    assert snapshot["timelineCursorMs"] == 1000
    assert "secret" not in str(snapshot)
    assert "Measured" not in str(snapshot)


@pytest.mark.asyncio
async def test_smart_turn_merges_incomplete_provider_endpoints_for_microphone():
    websocket = FakeWebSocket()
    segments = []
    analyzer = FakeSmartTurn(["INCOMPLETE", "COMPLETE"])

    async def connect(_url, **kwargs):
        assert kwargs["additional_headers"] == {"Authorization": "Bearer secret"}
        return websocket

    stream = SonioxMeetingStream(
        meeting_id="meeting-smart-turn",
        source="microphone",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=False,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=connect,
        session_id="smart-session",
        smart_turn_analyzer=analyzer,
    )
    await stream.start()
    stream.enqueue((2_000).to_bytes(2, "little", signed=True) * 160)
    await websocket.push(
        {
            "tokens": [
                {"text": "I think we should", "is_final": True, "start_ms": 0, "end_ms": 600},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: bool(segments))
    assert not any(segment.is_final for segment in segments)

    stream.enqueue((2_000).to_bytes(2, "little", signed=True) * 160)
    await websocket.push(
        {
            "tokens": [
                {"text": " ship Friday.", "is_final": True, "start_ms": 700, "end_ms": 1_100},
                {"text": "<end>", "is_final": True},
            ]
        }
    )
    await _eventually(lambda: any(segment.is_final for segment in segments))
    snapshot = stream.snapshot()
    await stream.stop()

    final = next(segment for segment in segments if segment.is_final)
    assert final.id == "live-microphone-smart-se-0"
    assert final.text == "I think we should ship Friday."
    assert analyzer.audio
    assert snapshot["smartTurn"] == {
        "enabled": True,
        "engine": "Pipecat local",
        "model": "Smart Turn V3",
        "analyses": 2,
        "incompleteTurns": 1,
        "failures": 0,
        "lastProbability": 0.42,
        "lastLatencyMs": 12.5,
    }
