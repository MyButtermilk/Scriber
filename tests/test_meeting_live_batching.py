"""Collected Meeting preview audio: fewer wakeups and messages, every byte and time kept."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from test_meeting_live_stt import FakeWebSocket, GatedFirstAudioWebSocket, _append, _eventually

from src import meeting_live_stt as live


def _packet(index: int, track: int = 0) -> bytes:
    return (index * 2 + track).to_bytes(4, "little") * 80  # 10 ms, unique per packet


class _Preview:
    """A two-track transcriber with a hand-operated batch timer and counted wakeups."""

    def __init__(self, sockets, **kwargs):
        self.sockets = iter(sockets)
        self.gaps: list[tuple[str, str]] = []
        self.wakeups = 0

        async def connect(_url, **_kwargs):
            return next(self.sockets)

        self.live = live.MeetingLiveTranscriber(
            meeting_id="batching",
            api_key="fixture",
            model="fixture",
            language="en",
            on_segment=lambda segment: _append([], segment),
            on_gap=lambda source, reason: _append(self.gaps, (source, reason)),
            connect_factory=connect,
            **kwargs,
        )
        self.live.loop = SimpleNamespace(call_soon_threadsafe=self._wake, call_later=None)

    def _wake(self, *_args):
        self.wakeups += 1

    def send(self, source, indexes, *, track=0, base=0.0):
        for index in indexes:
            self.live.enqueue_from_thread(source, _packet(index, track), base + index * 10.0)


def _audio(socket) -> list[bytes]:
    return [item for item in socket.sent if isinstance(item, bytes)]


@pytest.mark.asyncio
async def test_one_second_of_both_tracks_takes_twenty_wakeups_and_forty_messages():
    sockets = [FakeWebSocket(), FakeWebSocket()]
    preview = _Preview(sockets)
    await preview.live.start()
    for start in range(0, 100, 5):
        for index in range(start, start + 5):
            preview.send("microphone", [index])
            preview.send("system", [index], track=1)
        preview.live._deliver_pending()
    await _eventually(lambda: sum(len(_audio(socket)) for socket in sockets) == 40)
    await preview.live.stop()

    assert preview.wakeups == 20
    for track, socket in enumerate(sockets):
        assert b"".join(_audio(socket)) == b"".join(_packet(index, track) for index in range(100))
        assert len(_audio(socket)) == 20
        assert socket.sent[-1] == ""


@pytest.mark.asyncio
async def test_stop_right_after_speech_sends_collected_audio_before_the_end_marker():
    sockets = [FakeWebSocket(), FakeWebSocket()]
    preview = _Preview(sockets)
    await preview.live.start()
    preview.send("microphone", range(3))
    preview.send("system", range(7), track=1)
    await preview.live.stop()
    preview.send("microphone", [3])
    preview.live._deliver_pending()

    for track, (socket, count) in enumerate(zip(sockets, (3, 7), strict=True)):
        assert socket.sent[1:] == [b"".join(_packet(index, track) for index in range(count)), ""]


@pytest.mark.asyncio
async def test_stalled_track_does_not_hold_back_its_last_words(monkeypatch):
    monkeypatch.setattr(live, "_BATCH_SECONDS", 0.02)
    sockets = [FakeWebSocket(), FakeWebSocket()]
    preview = _Preview(sockets)
    preview.live.loop = asyncio.get_running_loop()
    await preview.live.start()
    try:
        await asyncio.to_thread(preview.send, "microphone", range(3))
        await _eventually(lambda: _audio(sockets[0]) == [b"".join(map(_packet, range(3)))])
        assert _audio(sockets[1]) == []
    finally:
        await preview.live.stop()


@pytest.mark.asyncio
async def test_timeline_gap_splits_the_batch_and_keeps_both_clocks_exact():
    sockets = [FakeWebSocket(), FakeWebSocket()]
    preview = _Preview(sockets, timeline_offsets={"microphone": 400, "system": 400})
    await preview.live.start()
    preview.send("microphone", [0, 1, 2, 50, 51], base=400.0)
    preview.live._deliver_pending()
    stream = preview.live.streams["microphone"]
    await asyncio.wait_for(stream.queue.join(), 5.0)

    assert [len(item) for item in _audio(sockets[0])] == [960, 640]
    assert stream._meeting_time_for_provider_ms(30, endpoint="end") == 430
    assert stream._meeting_time_for_provider_ms(30, endpoint="start") == 900
    assert stream._meeting_time_for_provider_ms(45, endpoint="end") == 915
    await preview.live.stop()


@pytest.mark.asyncio
async def test_lost_connection_keeps_the_clock_and_sends_later_audio_once():
    broken, system, replacement = FakeWebSocket(fail_binary_once=True), FakeWebSocket(), FakeWebSocket()
    preview = _Preview([broken, system, replacement])
    stream = preview.live.streams["microphone"]
    stream._reconnect_initial_delay_s = 0.01
    await preview.live.start()
    preview.send("microphone", range(10))
    preview.live._deliver_pending()
    await _eventually(lambda: bool(preview.gaps))
    preview.send("microphone", range(10, 20))
    preview.live._deliver_pending()
    await _eventually(lambda: bool(_audio(replacement)))

    assert _audio(broken) == []
    assert _audio(replacement) == [b"".join(map(_packet, range(10, 20)))]
    assert stream._meeting_time_for_provider_ms(50, endpoint="start") == 150
    assert preview.gaps == [("microphone", "live_stt_reconnect")]
    await preview.live.stop()


@pytest.mark.asyncio
async def test_slow_provider_still_keeps_about_the_newest_two_and_a_half_seconds():
    sockets = [GatedFirstAudioWebSocket(), FakeWebSocket()]
    preview = _Preview(sockets)
    await preview.live.start()
    stream = preview.live.streams["microphone"]
    for start in range(0, 600, 6):  # what a 50 ms timer collects on Windows
        preview.send("microphone", range(start, start + 6))
        preview.live._deliver_pending()
        if start == 0:
            await sockets[0].first_audio_started.wait()
    waiting = stream.queue.qsize()
    assert 2_300 <= waiting * 60 <= 2_700
    assert stream.dropped_frames == 99 - waiting
    await _eventually(lambda: bool(preview.gaps))
    sockets[0].release_first_audio.set()
    await asyncio.wait_for(stream.queue.join(), 5.0)

    kept = [*range(6), *range(600 - waiting * 6, 600)]
    assert b"".join(_audio(sockets[0])) == b"".join(map(_packet, kept))
    assert preview.gaps == [("microphone", "live_stt_backpressure")]
    await preview.live.stop()


@pytest.mark.asyncio
async def test_smart_turn_still_decides_speech_for_each_ten_milliseconds():
    seen = []
    analyzer = SimpleNamespace(append_audio=lambda pcm, speech: seen.append((pcm, speech)), clear=lambda: None)
    preview = _Preview([FakeWebSocket(), FakeWebSocket()], smart_turn_analyzer=analyzer)
    # One loud packet among nine quiet ones is not loud enough as one block.
    packets = [(600 if index == 4 else 0).to_bytes(2, "little") * 160 for index in range(10)]
    for index, packet in enumerate(packets):
        preview.live.enqueue_from_thread("microphone", packet, index * 10.0)
    preview.live._deliver_pending()

    assert seen == [(packet, index == 4) for index, packet in enumerate(packets)]
    assert not live._pcm_has_speech(b"".join(packets))


@pytest.mark.asyncio
async def test_blocked_event_loop_never_builds_one_huge_message():
    preview = _Preview([FakeWebSocket(), FakeWebSocket()])
    preview.send("system", range(300))
    preview.live._deliver_pending()
    queued = [preview.live.streams["system"].queue.get_nowait() for _ in range(30)]

    assert {len(frame.pcm) for frame in queued} == {live._MAX_BATCH_BYTES}
    assert b"".join(frame.pcm for frame in queued) == b"".join(map(_packet, range(300)))


@pytest.mark.asyncio
async def test_closed_event_loop_does_not_collect_audio_forever():
    preview = _Preview([FakeWebSocket(), FakeWebSocket()])

    def closed(*_args):
        raise RuntimeError("Event loop is closed")

    preview.live.loop.call_soon_threadsafe = closed
    for index in range(3):
        with pytest.raises(RuntimeError):
            preview.send("system", [index])
    assert not preview.live._pending
