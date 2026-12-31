"""Deterministic work limits for the best-effort Meeting preview. No actual provider or capture."""

from __future__ import annotations

import asyncio
import json
import weakref
from types import SimpleNamespace

import pytest
from test_meeting_live_stt import FakeWebSocket, _append, _eventually

from src import meeting_live_stt as live

_PCM = bytes(range(160)) * 2  # 10 ms of mono 16 kHz PCM16


def _stream(*, connect=None, segments=None) -> live.SonioxMeetingStream:
    if segments is None:
        segments = []

    async def open_socket(*args, **kwargs):
        assert connect is not None
        return connect()

    return live.SonioxMeetingStream(
        meeting_id="test-meeting",
        source="microphone",
        api_key="fixture",
        model="fixture",
        language="de",
        diarization=True,
        on_segment=lambda segment: _append(segments, segment),
        on_gap=lambda source, reason: _append([], (source, reason)),
        connect_factory=open_socket,
        session_id="test-session",
        timeline_offset_ms=400,
    )


@pytest.mark.asyncio
async def test_live_audio_keeps_each_frame_but_reuses_contiguous_clock_spans(monkeypatch):
    create_span = live._SentTimelineSpan
    allocations = 0

    def count_span(*args, **kwargs):
        nonlocal allocations
        allocations += 1
        return create_span(*args, **kwargs)

    monkeypatch.setattr(live, "_SentTimelineSpan", count_span)
    socket = FakeWebSocket()
    stream = _stream(connect=lambda: socket)
    frames = [i.to_bytes(2, "little") + _PCM[2:] for i in range(2_048)]
    await stream.start()
    try:
        for start in range(0, len(frames), 128):
            for frame in frames[start : start + 128]:
                stream.enqueue(frame)
            await asyncio.wait_for(stream.queue.join(), timeout=5.0)
    finally:
        await stream.stop()
    assert socket.sent[1:-1] == frames
    assert socket.sent[-1] == ""
    assert stream.dropped_frames == 0
    assert stream._meeting_time_for_provider_ms(20_480, endpoint="end") == 20_880
    assert allocations == 1


def test_live_timeline_seeks_both_sides_of_thousands_of_preview_gaps_in_logarithmic_work():
    reads = 0

    class CountedSpans(list):
        def __getitem__(self, index):
            nonlocal reads
            reads += 1
            return super().__getitem__(index)

        def __iter__(self):
            nonlocal reads
            for span in super().__iter__():
                reads += 1
                yield span

    stream = _stream()
    for index in range(4_096):
        stream._record_sent_frame(live._QueuedAudio(_PCM, 400 + index * 30))
    stream._sent_timeline_spans = CountedSpans(stream._sent_timeline_spans)
    for at in (0, 1, 2_047, 2_048, 4_095):
        start = 400 + at * 30
        translate = stream._meeting_time_for_provider_ms
        assert translate(at * 10, endpoint="start") == start
        assert translate(at * 10, endpoint="end") == (start - 20 if at else start)
        assert translate(at * 10 + 3, endpoint="start") == start + 3
        assert translate(at * 10 + 10, endpoint="end") == start + 10
    assert translate(-1, endpoint="end") == 400
    assert translate(40_970, endpoint="start") == 400 + 4_095 * 30 + 20
    assert reads <= 22 * 16


@pytest.mark.asyncio
async def test_reconnected_speakers_reuse_neither_old_ids_nor_old_labels():
    events = []
    sockets = [FakeWebSocket() for _ in range(4)]
    stream = _stream(connect=iter(sockets).__next__, segments=events)
    stream._reconnect_initial_delay_s = 0.01
    await stream.start()
    try:
        for index, socket in enumerate(sockets):
            await _eventually(lambda socket=socket: socket.sent)
            await socket.push(
                {"tokens": [{"text": "Test", "speaker": "a", "is_final": True}, {"text": "<end>", "is_final": True}]}
            )
            await _eventually(lambda index=index: len(events) == index + 1)
            if socket is not sockets[-1]:
                await socket.disconnect()
        assert [event.speaker_label for event in events] == ["You", "Speaker 2", "Speaker 3", "Speaker 4"]
        assert len(stream._speaker_numbers) == 1
    finally:
        await stream.stop()


@pytest.mark.asyncio
async def test_live_previews_do_not_rescan_or_keep_prior_provider_messages(monkeypatch):
    events = []
    stream = _stream(segments=events)
    reads = 0
    decoded_tokens = []

    class Token(dict):
        def get(self, key, default=None):
            nonlocal reads
            reads += 1
            return super().get(key, default)

    def decode(raw):
        payload = json.loads(raw)
        payload["tokens"] = [Token(t) for t in payload["tokens"]]
        decoded_tokens.extend(weakref.ref(t) for t in payload["tokens"])
        return payload

    class Messages:
        async def __aiter__(self):
            for idx in range(128):
                yield json.dumps(
                    {
                        "tokens": [
                            {
                                "text": f" {idx}",
                                "is_final": True,
                                "start_ms": idx * 100,
                                "end_ms": idx * 100 + 50,
                                "speaker": "one",
                            },
                            {"text": " …", "end_ms": idx * 100 + 80, "speaker": "one"},
                        ]
                    }
                )

    monkeypatch.setattr(live, "json", SimpleNamespace(loads=decode))
    await stream._receive_loop(Messages())
    assert len(events) == 128
    assert all(not item.is_final and item.speaker_label == "You" for item in events)
    for idx, item in enumerate(events):
        assert item.text == " ".join(map(str, range(idx + 1))) + " …"
        assert (item.start_ms, item.end_ms) == (400, 400 + idx * 100 + 80)
    assert stream.snapshot()["interimLatencySampleCount"] == 128
    assert reads <= 12 * len(decoded_tokens)
    assert all(ref() is None for ref in decoded_tokens)
    await stream._emit_final()
    assert events[-1].is_final
    assert events[-1].id == events[0].id
    assert events[-1].text == " ".join(map(str, range(128)))
    assert events[-1].end_ms == 13_150


@pytest.mark.asyncio
async def test_long_speaker_runs_release_consumed_provider_payloads_before_persistence(monkeypatch):
    observed = []
    decoded_tokens = []

    class Token(dict):
        pass

    def decode(raw):
        tokens = [Token(t) for t in json.loads(raw)["tokens"]]
        decoded_tokens.extend(weakref.ref(t) for t in tokens)
        return {"tokens": tokens}

    class Message:
        async def __aiter__(self):
            tokens = [
                {"text": f" {i}", "speaker": i % 2, "is_final": True, "start_ms": i * 10, "end_ms": i * 10 + 5}
                for i in range(512)
            ]
            yield json.dumps({"tokens": [*tokens, {"text": "<end>", "is_final": True}]})

    async def on_segment(item):
        if not observed:
            # Persistence can await a slow disk for each speaker. A decoded
            # token per word would pin the entire response across every wait.
            assert all(ref() is None for ref in decoded_tokens[:-1])
        observed.append((item.text, item.speaker_label, item.start_ms))

    stream = _stream()
    stream.on_segment = on_segment
    monkeypatch.setattr(live, "json", SimpleNamespace(loads=decode))
    await stream._receive_loop(Message())
    assert observed == [(str(i), "Speaker 2" if i % 2 else "You", 400 + i * 10) for i in range(512)]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_invalid_timestamp_cannot_discard_other_confirmed_words_in_same_message(confirmed):
    class Message:
        async def __aiter__(self):
            bad = {"text": "Fehler", "end_ms": "", "is_final": confirmed, "speaker": "b"}
            good = {"text": "Bestätigt.", "is_final": True, "speaker": "a"}
            end = {"text": "<end>", "is_final": True}
            # The first confirmed speaker must be emitted before a malformed
            # second speaker, even if a provisional token arrived first.
            yield json.dumps({"tokens": [good, bad, end] if confirmed else [bad, good, end]})

    events = []
    stream = _stream(segments=events)
    with pytest.raises(ValueError):
        await stream._receive_loop(Message())
    assert [(event.text, event.is_final) for event in events] == [("Bestätigt.", True)]


@pytest.mark.asyncio
async def test_empty_turn_with_no_valid_time_keeps_the_next_turn_in_the_same_message():
    class Message:
        async def __aiter__(self):
            end = {"text": "<end>", "is_final": True}
            blank = {"text": " ", "is_final": True, "start_ms": ""}
            word = {"text": "Hallo", "is_final": True, "start_ms": 8, "end_ms": 24}
            yield json.dumps({"tokens": [blank, end, word, end]})

    events = []
    await _stream(segments=events)._receive_loop(Message())
    assert [(e.text, e.start_ms, e.end_ms, e.is_final) for e in events] == [("Hallo", 408, 424, True)]
    assert events[0].id.endswith("-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("diarization", [False, True])
async def test_temporary_speaker_votes_never_leak_into_confirmed_words(diarization):
    socket = FakeWebSocket()
    events = []
    stream = _stream(connect=lambda: socket, segments=events)
    stream.diarization = diarization
    await stream.start()
    try:
        await socket.push(
            {
                "tokens": [
                    {"text": " ", "is_final": True, "start_ms": 8, "speaker": "whitespace"},
                    {"text": "Hallo", "is_final": True, "start_ms": 10, "end_ms": 49, "speaker": 0},
                    {"text": " vielleicht", "end_ms": 270, "speaker": 1},
                    {"text": " mal", "end_ms": 900, "speaker": 1},
                ]
            }
        )
        await socket.push(
            {
                "tokens": [
                    {"text": "!", "is_final": True, "end_ms": 54},
                    {"text": " Wie", "is_final": True, "start_ms": 60, "end_ms": 84, "speaker": 2},
                ]
            }
        )
        await socket.push(
            {
                "tokens": [
                    {"text": " geht's?", "is_final": True, "start_ms": 55, "end_ms": 190, "speaker": 2},
                    {"text": "<fin>", "is_final": True},
                ]
            }
        )
        await _eventually(lambda: len(events) == (4 if diarization else 3))
    finally:
        await stream.stop()
    expected = [
        ("Hallo vielleicht mal", False, "Speaker 2", 408, 1_300),
        ("Hallo! Wie", False, "You", 408, 484),
    ]
    if diarization:
        expected.extend([("Hallo!", True, "You", 408, 454), ("Wie geht's?", True, "Speaker 3", 455, 590)])
    else:
        expected.append(("Hallo! Wie geht's?", True, "Speaker 3", 408, 590))
    assert [(e.text, e.is_final, e.speaker_label, e.start_ms, e.end_ms) for e in events] == expected
