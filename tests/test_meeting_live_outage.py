"""Live preview must stay cheap while its provider is unreachable or flapping."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from itertools import repeat
from types import SimpleNamespace

import numpy as np
import pytest
from pipecat.audio.turn.smart_turn import base_smart_turn

from src.meeting_live_stt import SonioxMeetingStream


class RecordingSmartTurn(base_smart_turn.BaseSmartTurn):
    """Pipecat's real buffering, recording what the model would receive."""

    def __init__(self) -> None:
        super().__init__()
        self.set_sample_rate(16_000)
        self.model_input = np.empty(0, dtype=np.float32)

    def _predict_endpoint(self, audio_array):
        self.model_input = audio_array
        return {"prediction": 0, "probability": 0.25}


class VirtualClockLoop(asyncio.SelectorEventLoop):
    """Skip every wait, so minutes of an outage run at once with exact times."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0
        select = self._selector.select

        def advance(timeout=None):
            assert timeout is not None, "the stream waits for something that never happens"
            self.now += timeout
            return select(0)

        self._selector.select = advance

    def time(self) -> float:
        return self.now


class AnswerOnceSocket:
    """Accept the session, answer once and drop it after ``hold_s``."""

    def __init__(self, hold_s: float = 0.0):
        self.hold_s = hold_s
        self.answered = False
        self.finishing = asyncio.Event()

    async def send(self, value):
        if value == "":
            self.finishing.set()

    async def close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.answered:
            with suppress(TimeoutError):
                await asyncio.wait_for(self.finishing.wait(), timeout=self.hold_s)
            raise ConnectionError("synthetic drop")
        self.answered = True
        return json.dumps({"tokens": []})


async def _ignore(*_args):
    pass


def _stream(**kwargs) -> SonioxMeetingStream:
    options = {"on_segment": _ignore, "on_gap": _ignore, **kwargs}
    return SonioxMeetingStream(
        meeting_id="outage",
        source="microphone",
        api_key="secret",
        model="stt-rt-v5",
        language="en",
        diarization=True,
        **options,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("packet_ms", [10, 20, 100])
async def test_smart_turn_buffer_is_bounded_without_changing_the_model_input(packet_ms, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(
        base_smart_turn, "time", SimpleNamespace(monotonic=lambda: clock.now, perf_counter=lambda: clock.now)
    )
    trimmed, reference = RecordingSmartTurn(), RecordingSmartTurn()
    assert trimmed.params.max_duration_secs == 8, "Pipecat changed the window that _SMART_TURN_WINDOW_BYTES assumes"
    stream = _stream(smart_turn_analyzer=trimmed)
    rng = np.random.default_rng(1)
    peak_ms = 0.0
    # Leading quiet, then a turn shorter than, around and far beyond the window.
    for quiet_s, turn_s in ((0, 2), (1, 7), (2, 7.6), (0, 8), (12, 8.3), (1, 15.9), (0, 16), (2, 47), (0, 130)):
        for index in range(round((quiet_s + turn_s) * 1000 / packet_ms)):
            at_s = index * packet_ms / 1000 - quiet_s
            # Speech has 1 s pauses, which are too short to end the turn.
            speaking = at_s >= 0 and at_s % 5 < 4
            pcm = (
                rng.integers(-3000, 3000, packet_ms * 16, dtype="<i2") if speaking else np.zeros(packet_ms * 16, "<i2")
            )
            stream.enqueue(pcm.tobytes())
            reference.append_audio(pcm.tobytes(), speaking)
            clock.now += packet_ms / 1000
            peak_ms = max(peak_ms, sum(chunk.nbytes for _, chunk in trimmed._audio_buffer) / 32)
        await trimmed.analyze_end_of_turn()
        await reference.analyze_end_of_turn()
        assert np.array_equal(trimmed.model_input, reference.model_input)
        trimmed.clear()
        reference.clear()

    assert stream.smart_turn_failures == 0
    assert peak_ms <= 16_100


@pytest.mark.asyncio
async def test_smart_turn_trim_keeps_the_audio_an_analysis_is_reading():
    analyzer = RecordingSmartTurn()
    stream = _stream(smart_turn_analyzer=analyzer)
    packet = (2_000).to_bytes(2, "little", signed=True) * 1_600
    for _ in range(150):
        stream.enqueue(packet)
    reading = analyzer._audio_buffer
    first = reading[0]
    for _ in range(80):
        stream.enqueue(packet)
    assert analyzer._audio_buffer is not reading
    assert reading[0] is first


@pytest.mark.asyncio
async def test_smart_turn_trim_failure_keeps_provider_audio_flowing():
    # Stands for a Pipecat release that renames its private buffer.
    analyzer = SimpleNamespace(append_audio=lambda _pcm, _speech: None)
    stream = _stream(smart_turn_analyzer=analyzer)
    for _ in range(100):
        stream.enqueue(b"\1\0" * 1_600)
    assert stream.queue.qsize() == 100
    assert stream.dropped_frames == 0
    assert stream.smart_turn_failures == 1
    assert stream.smart_turn_analyzer is None


def _run_outage(holds, *, until_s: float) -> tuple[list[float], list[str]]:
    """Return when the stream connected and what it reported, for connections that hold this long."""
    connected_at, statuses = [], []
    holds = iter(holds)

    async def on_status(_source, status, _count):
        statuses.append(status)

    async def connect(_url, **_kwargs):
        connected_at.append(round(asyncio.get_running_loop().time(), 3))
        return AnswerOnceSocket(hold_s=next(holds))

    async def run():
        stream = _stream(connect_factory=connect, on_status=on_status)
        await stream.start()
        await asyncio.sleep(until_s)
        await stream.stop()

    asyncio.run(run(), loop_factory=VirtualClockLoop)
    return connected_at, statuses


def test_peer_that_answers_once_and_closes_is_not_reconnected_in_a_tight_loop():
    connected_at, statuses = _run_outage(repeat(0.05), until_s=600)

    assert connected_at[:6] == [0.0, 0.25, 0.75, 1.75, 3.75, 7.75]
    assert len(connected_at) <= 600 / 5 + 5
    # Every outage is still announced once and ends with the first answer.
    assert statuses[:4] == ["reconnecting", "recovered", "reconnecting", "recovered"]
    assert len(statuses) <= 2 * len(connected_at)


def test_connection_that_held_reconnects_at_once_and_resets_the_delay():
    connected_at, _ = _run_outage([0, 0, 5, 0, 3600], until_s=60)

    # Two quick drops wait 0.25 s and 0.5 s. The drop after 5 s does not wait,
    # and the next quick drop starts again at 0.25 s.
    assert connected_at == [0.0, 0.25, 0.75, 5.75, 6.0]


@pytest.mark.asyncio
async def test_stop_during_reconnect_backoff_returns_promptly():
    outage = asyncio.Event()

    async def on_gap(_source, _reason):
        outage.set()

    async def connect(_url, **_kwargs):
        return AnswerOnceSocket()

    stream = _stream(connect_factory=connect, on_gap=on_gap, reconnect_initial_delay_s=30.0, reconnect_max_delay_s=30.0)
    await stream.start()
    await asyncio.wait_for(outage.wait(), timeout=5)
    await asyncio.sleep(0.05)
    supervisor = stream.supervisor_task
    await asyncio.wait_for(stream.stop(), timeout=2)

    assert supervisor is not None and supervisor.done() and not supervisor.cancelled()
    assert stream.reconnect_attempts == 0
