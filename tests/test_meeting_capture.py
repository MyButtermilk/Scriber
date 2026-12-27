from __future__ import annotations

import errno
import hashlib
import io
import threading
import time
import wave

import pytest
from migrated_database import migrated_database  # noqa: F401

from src import database, meeting_capture
from src.data.meeting_store import MeetingConflict, MeetingCreate, MeetingStore
from src.meeting_capture import (
    MeetingAudioRecorder,
    MeetingCaptureStats,
    MeetingDeviceLevelProbe,
)
from src.runtime.audio_frame_pipe import AUDIO_FRAME_FLAG_END_OF_STREAM, AudioFrameHeader, encode_audio_frame

pytestmark = pytest.mark.usefixtures("migrated_database")


class ReaderFactory:
    def __init__(self, streams: dict[str, bytes]):
        self.streams = streams

    def __call__(self, path: str, *_args, **_kwargs):
        return io.BytesIO(self.streams[path])


class RecorderReaderFactory(ReaderFactory):
    """Provide EOF-only peers when a test exercises one Meeting track."""

    def __call__(self, path: str, *_args, **_kwargs):
        return io.BytesIO(self.streams.get(path, b""))


def meeting_capture_sources(microphone_pipe: str) -> list[dict[str, str]]:
    return [
        {"source": "microphone", "framePipe": microphone_pipe},
        {"source": "system", "framePipe": f"{microphone_pipe}-system"},
        {"source": "mic_clean", "framePipe": f"{microphone_pipe}-mic-clean"},
    ]


def write_pcm_wav(path, *, frames=16_000, sample_rate=16_000):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(b"\0\0" * frames)
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("sources", "missing"),
    [
        ([], "mic_clean, microphone, system"),
        ([{"source": "microphone", "framePipe": "mic"}], "mic_clean, system"),
        (
            [
                {"source": "microphone", "framePipe": "mic"},
                {"source": "system", "framePipe": "system"},
            ],
            "mic_clean",
        ),
    ],
)
def test_meeting_recorder_rejects_incomplete_required_source_set(tmp_path, sources, missing):
    recorder = MeetingAudioRecorder("meeting", tmp_path, object())

    with pytest.raises(ValueError, match=rf"required audio sources: {missing}"):
        recorder.start(sources)

    assert recorder._threads == []
    assert recorder.snapshot() == {}
    assert not recorder.root.exists()


def test_meeting_recorder_rejects_duplicate_source_before_starting_readers(tmp_path):
    sources = meeting_capture_sources("mic")
    sources.append({"source": "microphone", "framePipe": "duplicate-mic"})
    recorder = MeetingAudioRecorder("meeting", tmp_path, object())

    with pytest.raises(ValueError, match="duplicated an audio source"):
        recorder.start(sources)

    assert recorder._threads == []
    assert recorder.snapshot() == {}
    assert not recorder.root.exists()


def test_meeting_recorder_rejects_reused_pipe_before_starting_readers(tmp_path):
    sources = meeting_capture_sources("mic")
    sources[1]["framePipe"] = sources[0]["framePipe"]
    recorder = MeetingAudioRecorder("meeting", tmp_path, object())

    with pytest.raises(ValueError, match="reused an audio frame pipe"):
        recorder.start(sources)

    assert recorder._threads == []
    assert recorder.snapshot() == {}
    assert not recorder.root.exists()


def test_meeting_recorder_rejects_required_source_without_pipe(tmp_path):
    sources = meeting_capture_sources("mic")
    sources[1]["framePipe"] = ""
    recorder = MeetingAudioRecorder("meeting", tmp_path, object())

    with pytest.raises(ValueError, match="omitted a required frame pipe"):
        recorder.start(sources)

    assert recorder._threads == []
    assert recorder.snapshot() == {}
    assert not recorder.root.exists()


def test_meeting_recorder_rotates_durable_wav_chunks(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Capture", consent_confirmed=True))["id"]

    frames = b"".join(
        encode_audio_frame(
            AudioFrameHeader(
                payload_len=20,
                sequence=sequence,
                timestamp_micros=sequence * 1_000_000,
                frame_count=10,
                channels=1,
            ),
            bytes([sequence + 1]) * 20,
        )
        for sequence in range(2)
    )
    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meeting-audio",
        store,
        sample_rate=10,
        chunk_seconds=1,
        reader_factory=RecorderReaderFactory({"mic-pipe": frames}),
    )
    recorder.start(meeting_capture_sources("mic-pipe"))
    deadline = time.monotonic() + 2
    while recorder.snapshot()["microphone"]["chunks"] < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    snapshot = recorder.stop()

    assert snapshot["microphone"]["frames"] == 2
    assert snapshot["microphone"]["chunks"] == 2
    rows = (
        database._get_connection()
        .execute("SELECT sequence, state, sha256 FROM meeting_audio_chunks ORDER BY sequence")
        .fetchall()
    )
    assert [row["sequence"] for row in rows] == [0, 1]
    assert all(row["state"] == "complete" and len(row["sha256"]) == 64 for row in rows)
    assert len(list((tmp_path / "meeting-audio" / meeting_id / "audio").glob("*.wav"))) == 2
    database._close_all_connections()


@pytest.mark.parametrize("fragment", [356, 7])
def test_three_tracks_round_trip_complete_or_fragmented_packets(monkeypatch, tmp_path, fragment):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "packets.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Packets", consent_confirmed=True))["id"]

    class Pipe(io.RawIOBase):
        def __init__(self, track):
            self.reads = 0
            self.pcm = [((i + 1) * track).to_bytes(2, "little") * 160 for i in range(100)]
            frames = [
                encode_audio_frame(AudioFrameHeader(320, i, 10_000 * i, 160, 1), pcm) for i, pcm in enumerate(self.pcm)
            ]
            self.stream = io.BytesIO(
                b"".join(frames) + AudioFrameHeader(0, 100, 1_000_000, 0, 1, AUDIO_FRAME_FLAG_END_OF_STREAM).encode()
            )

        def readable(self):
            return True

        def readinto(self, target):
            self.reads += 1
            return self.stream.readinto(memoryview(target)[:fragment])

    sources = meeting_capture_sources("pipe")
    pipes = {item["framePipe"]: Pipe(i) for i, item in enumerate(sources, 1)}
    delivered = {item["source"]: [] for item in sources}

    def open_pipe(path, _mode, *, buffering):
        return io.BufferedReader(pipes[path], buffering) if buffering else pipes[path]

    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path,
        store,
        chunk_seconds=1,
        reader_factory=open_pipe,
        on_pcm=lambda source, payload, header, start_ms: delivered[source].append((header.sequence, payload, start_ms)),
    )
    try:
        recorder.start(sources)
        for thread in recorder._threads:
            thread.join(3)
        snapshot = recorder.stop()
        for item in sources:
            source = item["source"]
            pipe = pipes[item["framePipe"]]
            assert snapshot[source]["audioFrames"] == 16_000
            assert snapshot[source]["payloadBytes"] == 32_000
            assert snapshot[source]["errorCode"] == ""
            assert delivered[source] == [(i, pcm, i * 10) for i, pcm in enumerate(pipe.pcm)]
            if fragment == 356:
                assert pipe.reads == 101
            (row,) = store.audio_chunks(meeting_id, source)
            assert (row["startedAtMs"], row["endedAtMs"]) == (0, 1_000)
            path = tmp_path / row["relativePath"]
            assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
            with wave.open(str(path), "rb") as reader:
                assert (reader.getframerate(), reader.getnchannels(), reader.getsampwidth()) == (16_000, 1, 2)
                assert reader.readframes(16_000) == b"".join(pipe.pcm)
        assert not list(recorder.root.glob("*.partial.wav"))
    finally:
        database._close_all_connections()


def test_startup_store_error_settles_all_readers_without_opening_a_pipe(tmp_path):
    class MissingMeeting:
        def next_audio_chunk_sequence(self, *_):
            raise FileNotFoundError("missing")

    recorder = MeetingAudioRecorder("missing", tmp_path, MissingMeeting(), reader_open_timeout_seconds=0.1)
    with pytest.raises(RuntimeError, match="reader startup failed"):
        recorder.start(meeting_capture_sources("pipe"))
    assert not recorder._threads
    assert {row["errorCode"] for row in recorder.snapshot().values()} == {"FileNotFoundError"}


def test_orphaned_partial_chunks_are_quarantined(tmp_path):
    partial = tmp_path / "meeting-audio" / "meeting-1" / "audio" / "system-000001.partial.wav"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"incomplete")
    assert MeetingAudioRecorder.quarantine_orphaned_partials(tmp_path / "meeting-audio") == 1
    assert not partial.exists()
    assert (partial.parent / "quarantine" / partial.name).read_bytes() == b"incomplete"


def test_meeting_device_probe_reports_levels_without_persisting_audio(tmp_path):
    samples = (0, 16_384, -16_384, 32_767)
    pcm = b"".join(sample.to_bytes(2, "little", signed=True) for sample in samples)
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=len(samples),
            channels=1,
        ),
        pcm,
    )
    probe = MeetingDeviceLevelProbe(reader_factory=ReaderFactory({"mic-pipe": frame}))
    probe.start([{"source": "microphone", "framePipe": "mic-pipe"}])
    deadline = time.monotonic() + 1
    while probe.snapshot()["microphone"]["frames"] < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    snapshot = probe.stop()

    assert snapshot["microphone"]["active"] is True
    assert snapshot["microphone"]["audioFrames"] == 4
    assert snapshot["microphone"]["payloadBytes"] == len(pcm)
    assert 0.60 < snapshot["microphone"]["rms"] < 0.62
    assert snapshot["microphone"]["peak"] > 0.99
    assert snapshot["microphone"]["readerAlive"] is False
    assert list(tmp_path.iterdir()) == []


def test_meeting_device_probe_uses_shared_pcm_metrics(monkeypatch):
    pcm = (4_096).to_bytes(2, "little", signed=True) * 160
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=160,
            channels=1,
        ),
        pcm,
    )
    calls: list[bytes] = []
    real_metrics = meeting_capture.pcm16le_metrics

    def record_metrics(payload):
        calls.append(bytes(payload))
        return real_metrics(payload)

    monkeypatch.setattr(meeting_capture, "pcm16le_metrics", record_metrics)
    probe = MeetingDeviceLevelProbe(reader_factory=ReaderFactory({"mic-pipe": frame}))
    probe.start([{"source": "microphone", "framePipe": "mic-pipe"}])
    deadline = time.monotonic() + 1
    while probe.snapshot()["microphone"]["frames"] < 1 and time.monotonic() < deadline:
        time.sleep(0.005)

    snapshot = probe.stop()

    assert calls == [pcm]
    assert snapshot["microphone"]["payloadBytes"] == len(pcm)


def test_meeting_device_probe_reports_reader_stop_timeout_and_retains_thread_for_join():
    read_started = threading.Event()
    release_read = threading.Event()

    class BlockingReader:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1):
            read_started.set()
            release_read.wait(timeout=2)
            return b""

    probe = MeetingDeviceLevelProbe(reader_factory=lambda *_args, **_kwargs: BlockingReader())
    probe.start([{"source": "microphone", "framePipe": "mic-pipe"}])
    assert read_started.wait(timeout=15.0)
    assert probe.snapshot()["microphone"]["readerAlive"] is True

    timed_out = probe.stop(timeout=0.01)

    assert timed_out["microphone"]["readerAlive"] is True
    assert timed_out["microphone"]["errorCode"] == "reader_stop_timeout"
    with pytest.raises(RuntimeError, match="reader is still active"):
        probe.start([{"source": "microphone", "framePipe": "replacement"}])

    release_read.set()
    deadline = time.monotonic() + 1
    while probe.snapshot()["microphone"]["readerAlive"] and time.monotonic() < deadline:
        time.sleep(0.005)
    joined = probe.stop(timeout=1)
    assert joined["microphone"]["readerAlive"] is False


def test_meeting_device_probe_keeps_frames_valid_when_native_pipe_closes():
    pcm = (8_192).to_bytes(2, "little", signed=True) * 160
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=160,
            channels=1,
        ),
        pcm,
    )

    class NativeCloseReader(io.BytesIO):
        def read(self, size=-1):
            if self.tell() >= len(frame):
                raise OSError(errno.EPIPE, "synthetic native stop")
            return super().read(size)

    probe = MeetingDeviceLevelProbe(reader_factory=lambda *_args, **_kwargs: NativeCloseReader(frame))
    probe.start([{"source": "microphone", "framePipe": "mic-pipe"}])
    deadline = time.monotonic() + 1
    while probe.snapshot()["microphone"]["frames"] < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    snapshot = probe.stop()

    assert snapshot["microphone"]["frames"] == 1
    assert snapshot["microphone"]["active"] is True
    assert snapshot["microphone"]["errorCode"] == ""
    assert snapshot["microphone"]["readerAlive"] is False


@pytest.mark.parametrize("during_stop", [False, True])
def test_meeting_recorder_surfaces_disk_full_without_persisting_incomplete_chunk(monkeypatch, tmp_path, during_stop):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Disk full", consent_confirmed=True))["id"]
    pcm = b"\0\0" * 160
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=160,
            channels=1,
        ),
        pcm,
    )

    class DiskFullWriter:
        def setnchannels(self, _value):
            pass

        def setsampwidth(self, _value):
            pass

        def setframerate(self, _value):
            pass

        def writeframesraw(self, _payload):
            if during_stop:
                recorder.prepare_for_expected_disconnect()
            raise OSError(errno.ENOSPC, "synthetic disk full")

        def close(self):
            pass

    monkeypatch.setattr("src.meeting_capture.wave.open", lambda *_args, **_kwargs: DiskFullWriter())
    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meeting-audio",
        store,
        reader_factory=RecorderReaderFactory({"mic-pipe": frame}),
    )
    recorder.start(meeting_capture_sources("mic-pipe"))
    deadline = time.monotonic() + 1
    while not recorder.snapshot()["microphone"]["errorCode"] and time.monotonic() < deadline:
        time.sleep(0.005)
    snapshot = recorder.stop()

    assert snapshot["microphone"]["errorCode"] == "disk_full"
    assert snapshot["microphone"]["chunks"] == 0
    assert (
        database._get_connection()
        .execute("SELECT COUNT(*) FROM meeting_audio_chunks WHERE meeting_id=?", (meeting_id,))
        .fetchone()[0]
        == 0
    )
    database._close_all_connections()


def test_meeting_recorder_retries_transient_named_pipe_open(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Resume", consent_confirmed=True))["id"]
    pcm = b"\0\0" * 160
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=160,
            channels=1,
        ),
        pcm,
    )

    class TransientPipeFactory:
        calls = 0

        def __call__(self, _path, *_args, **_kwargs):
            if _path != "mic-pipe":
                return io.BytesIO(b"")
            self.calls += 1
            if self.calls < 3:
                raise OSError(errno.ENOENT, "synthetic named-pipe startup race")
            return io.BytesIO(frame)

    factory = TransientPipeFactory()
    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meeting-audio",
        store,
        reader_factory=factory,
        reader_open_timeout_seconds=0.25,
    )
    recorder.start(meeting_capture_sources("mic-pipe"))
    snapshot = recorder.stop()

    assert factory.calls == 3
    assert snapshot["microphone"]["frames"] == 1
    assert snapshot["microphone"]["errorCode"] == ""
    database._close_all_connections()


def test_meeting_recorder_rejects_sources_that_never_open(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "meetings.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Resume failure", consent_confirmed=True))["id"]

    def unavailable_pipe(*_args, **_kwargs):
        raise OSError(errno.ENOENT, "synthetic unavailable pipe")

    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meeting-audio",
        store,
        reader_factory=unavailable_pipe,
        reader_open_timeout_seconds=0.05,
    )
    with pytest.raises(RuntimeError, match="microphone:pipe_unavailable"):
        recorder.start(meeting_capture_sources("missing-pipe"))

    assert recorder.snapshot()["microphone"]["errorCode"] == "FileNotFoundError"
    assert not list((tmp_path / "meeting-audio" / meeting_id / "audio").glob("*.partial.wav"))
    database._close_all_connections()


def test_expected_native_disconnect_clears_only_pipe_errors(tmp_path):
    recorder = MeetingAudioRecorder("meeting", tmp_path, object())
    recorder._stats = {
        "microphone": MeetingCaptureStats(error_code="OSError"),
        "system": MeetingCaptureStats(error_code="disk_full"),
    }

    snapshot = recorder.stop(expected_disconnect=True)

    assert snapshot["microphone"]["errorCode"] == ""
    assert snapshot["system"]["errorCode"] == "disk_full"


@pytest.mark.parametrize("expected", [True, False])
def test_windows_pipe_disconnect_commits_partial_before_resume(monkeypatch, tmp_path, expected):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "pause-resume.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Pause and resume"))["id"]
    pcm = b"\0\0" * 160
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=160,
            channels=1,
        ),
        pcm,
    )
    disconnect = threading.Event()

    class WindowsNamedPipeReader:
        def __init__(self):
            self.buffer = io.BytesIO(frame)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size=-1):
            payload = self.buffer.read(size)
            if payload:
                return payload
            disconnect.wait(timeout=2)
            raise OSError(errno.EINVAL, "synthetic Windows named-pipe stop")

    readers = {
        "first-pipe": lambda: WindowsNamedPipeReader(),
        "second-pipe": lambda: io.BytesIO(frame),
    }
    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meetings",
        store,
        reader_factory=lambda path, *_args, **_kwargs: readers.get(path, lambda: io.BytesIO(b""))(),
    )
    recorder.start(meeting_capture_sources("first-pipe"))
    deadline = time.monotonic() + 1
    while recorder.snapshot()["microphone"]["frames"] < 1 and time.monotonic() < deadline:
        time.sleep(0.005)

    # The backend arms this boundary before asking Rust to pause. Windows then
    # reports EINVAL instead of a clean EOF as the named pipe disappears.
    if expected:
        recorder.prepare_for_expected_disconnect()
        disconnect.set()
    else:
        # A lost source, such as an unplugged headset, arms nothing. The watchdog
        # still has to see the error, but the recorded audio must survive.
        disconnect.set()
        deadline = time.monotonic() + 1
        while not recorder.snapshot()["microphone"]["errorCode"] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert recorder.snapshot()["microphone"]["errorCode"] == "OSError"
    first = recorder.stop(expected_disconnect=True)

    assert first["microphone"]["errorCode"] == ""
    assert first["microphone"]["chunks"] == 1
    assert not list(recorder.root.glob("*.partial.wav"))
    assert [row["sequence"] for row in store.audio_chunks(meeting_id, "microphone")] == [0]

    # An earlier storage error can leave a partial without a database row. It is
    # moved aside, never overwritten, and does not block the resumed recording.
    (recorder.root / "microphone-000001.partial.wav").write_bytes(b"unfinished")
    # A resumed native session must publish the next deterministic sequence,
    # rather than collide with the partial left by the pause boundary.
    recorder.start(meeting_capture_sources("second-pipe"))
    deadline = time.monotonic() + 1
    while recorder.snapshot()["microphone"]["chunks"] < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    second = recorder.stop()

    assert second["microphone"]["errorCode"] == ""
    assert [row["sequence"] for row in store.audio_chunks(meeting_id, "microphone")] == [0, 1]
    assert not list(recorder.root.glob("*.partial.wav"))
    kept = list((recorder.root / "quarantine").iterdir())
    assert [path.read_bytes() for path in kept] == [b"unfinished"]
    database._close_all_connections()


def test_recovery_finishes_prepared_partial_after_crash(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "prepared-partial.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Prepared partial"))["id"]
    root = tmp_path / "meetings"
    partial = root / meeting_id / "audio" / "microphone-000000.partial.wav"
    digest = write_pcm_wav(partial)
    store.prepare_audio_chunk(
        meeting_id,
        source="microphone",
        sequence=0,
        relative_path=f"{meeting_id}/audio/microphone-000000.wav",
        started_at_ms=0,
        ended_at_ms=1_000,
        sha256=digest,
    )

    result = store.reconcile_audio_chunks(root)

    final = partial.with_name("microphone-000000.wav")
    assert result["completed"] == 1
    assert final.is_file() and not partial.exists()
    assert final.read_bytes() and hashlib.sha256(final.read_bytes()).hexdigest() == digest
    assert store.audio_chunks(meeting_id)[0]["state"] == "complete"
    assert store.transcript_checkpoints(meeting_id)[0]["frontiers"]["logical"] == {"microphone": 1_000}
    database._close_all_connections()


def test_recovery_finishes_prepared_final_after_rename_crash(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "prepared-final.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Prepared final"))["id"]
    root = tmp_path / "meetings"
    final = root / meeting_id / "audio" / "system-000000.wav"
    digest = write_pcm_wav(final)
    store.prepare_audio_chunk(
        meeting_id,
        source="system",
        sequence=0,
        relative_path=f"{meeting_id}/audio/system-000000.wav",
        started_at_ms=0,
        ended_at_ms=1_000,
        sha256=digest,
    )

    assert store.reconcile_audio_chunks(root)["completed"] == 1
    assert final.is_file()
    assert store.audio_chunks(meeting_id, "system")[0]["sha256"] == digest
    database._close_all_connections()


def test_recovery_defers_database_failure_without_losing_final(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "prepared-db-failure.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Prepared DB failure"))["id"]
    root = tmp_path / "meetings"
    final = root / meeting_id / "audio" / "system-000000.wav"
    digest = write_pcm_wav(final)
    store.prepare_audio_chunk(
        meeting_id,
        source="system",
        sequence=0,
        relative_path=f"{meeting_id}/audio/system-000000.wav",
        started_at_ms=0,
        ended_at_ms=1_000,
        sha256=digest,
    )
    with database._get_connection() as conn:
        conn.execute(
            """CREATE TRIGGER reject_recovery_checkpoint
               BEFORE INSERT ON meeting_transcript_checkpoints
               BEGIN SELECT RAISE(ABORT, 'synthetic checkpoint failure'); END"""
        )
        conn.commit()

    first = store.reconcile_audio_chunks(root)
    raw = (
        database._get_connection()
        .execute("SELECT state FROM meeting_audio_chunks WHERE meeting_id=?", (meeting_id,))
        .fetchone()
    )
    assert first["deferred"] == 1
    assert raw["state"] == "prepared" and final.is_file()

    with database._get_connection() as conn:
        conn.execute("DROP TRIGGER reject_recovery_checkpoint")
        conn.commit()
    assert store.reconcile_audio_chunks(root)["completed"] == 1
    assert store.audio_chunks(meeting_id)[0]["state"] == "complete"
    database._close_all_connections()


def test_legacy_rowless_final_is_only_adopted_at_unambiguous_next_sequence(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "legacy-orphan.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Legacy orphan"))["id"]
    root = tmp_path / "meetings"
    valid = root / meeting_id / "audio" / "microphone-000000.wav"
    write_pcm_wav(valid)

    assert store.reconcile_audio_chunks(root)["adopted"] == 1
    assert store.audio_chunks(meeting_id, "microphone")[0]["sequence"] == 0

    ambiguous = root / meeting_id / "audio" / "microphone-000002.wav"
    write_pcm_wav(ambiguous)
    result = store.reconcile_audio_chunks(root)
    assert result["quarantined"] == 1
    assert not ambiguous.exists()
    assert (ambiguous.parent / "quarantine" / ambiguous.name).is_file()
    database._close_all_connections()


def test_recorder_never_overwrites_unknown_final(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "no-overwrite.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="No overwrite"))["id"]
    final = tmp_path / "meetings" / meeting_id / "audio" / "microphone-000000.wav"
    final.parent.mkdir(parents=True)
    sentinel = b"unknown-existing-audio"
    final.write_bytes(sentinel)
    pcm = b"\0\0" * 160
    frame = encode_audio_frame(
        AudioFrameHeader(
            payload_len=len(pcm),
            sequence=0,
            timestamp_micros=0,
            frame_count=160,
            channels=1,
        ),
        pcm,
    )
    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meetings",
        store,
        reader_factory=RecorderReaderFactory({"mic-pipe": frame}),
    )

    recorder.start(meeting_capture_sources("mic-pipe"))
    deadline = time.monotonic() + 1
    while not recorder.snapshot()["microphone"]["errorCode"] and time.monotonic() < deadline:
        time.sleep(0.005)
    recorder.stop()

    assert recorder.snapshot()["microphone"]["errorCode"] == "FileExistsError"
    assert final.read_bytes() == sentinel
    assert not list(final.parent.glob("*.partial.wav"))
    assert (
        database._get_connection()
        .execute("SELECT COUNT(*) FROM meeting_audio_chunks WHERE meeting_id=?", (meeting_id,))
        .fetchone()[0]
        == 0
    )
    database._close_all_connections()


def test_stop_retains_blocked_reader_and_prevents_restart(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "blocked-reader.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Blocked reader"))["id"]
    release = threading.Event()

    class BlockingReader:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size=-1):
            release.wait(timeout=2)
            return b""

    recorder = MeetingAudioRecorder(
        meeting_id,
        tmp_path / "meetings",
        store,
        reader_factory=lambda path, *_args, **_kwargs: BlockingReader() if path == "blocked" else io.BytesIO(b""),
    )
    recorder.start(meeting_capture_sources("blocked"))

    with pytest.raises(RuntimeError, match="did not stop"):
        recorder.stop(timeout=0.01)
    assert len(recorder._threads) == 1 and recorder._threads[0].is_alive()
    with pytest.raises(RuntimeError, match="still active"):
        recorder.start(meeting_capture_sources("second"))

    release.set()
    recorder.stop(timeout=1)
    assert recorder._threads == []
    database._close_all_connections()


def test_prepared_sequence_is_immutable(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "immutable-sequence.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    meeting_id = store.create(MeetingCreate(title="Immutable sequence"))["id"]
    kwargs = {
        "source": "system",
        "sequence": 0,
        "relative_path": f"{meeting_id}/audio/system-000000.wav",
        "started_at_ms": 0,
        "ended_at_ms": 1_000,
        "sha256": "a" * 64,
    }
    store.prepare_audio_chunk(meeting_id, **kwargs)
    with pytest.raises(MeetingConflict, match="already reserved"):
        store.prepare_audio_chunk(meeting_id, **{**kwargs, "sha256": "b" * 64})
    raw = (
        database._get_connection()
        .execute("SELECT state,sha256 FROM meeting_audio_chunks WHERE meeting_id=?", (meeting_id,))
        .fetchone()
    )
    assert (raw["state"], raw["sha256"]) == ("prepared", "a" * 64)
    database._close_all_connections()
