"""Measure synthetic meeting capture costs without devices, providers or user data."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import database  # noqa: E402
from src.data.meeting_store import MeetingCreate, MeetingStore  # noqa: E402
from src.meeting_capture import MeetingAudioRecorder  # noqa: E402
from src.runtime.audio_frame_pipe import (  # noqa: E402
    AUDIO_FRAME_FLAG_END_OF_STREAM,
    AudioFrameHeader,
    encode_audio_frame,
)

SOURCES = ("microphone", "system", "mic_clean")
MEETING_ID = "a" * 32


def checkpoints(store: MeetingStore, minutes: int) -> dict:
    """Time the three durable commits per 30 s, excluding synthetic input setup."""
    conn = database._get_connection()
    elapsed = []
    changes = cpu_ns = 0
    count = 0
    for sequence in range(minutes * 2):
        end = (sequence + 1) * 30_000
        segments = []
        while count * 4000 + 3700 <= end:
            segments.append(
                {
                    "id": f"segment-{count}",
                    "revision": "live",
                    "source": SOURCES[count % 2],
                    "sequence": count // 2,
                    "startMs": count * 4000 + 100,
                    "endMs": count * 4000 + 3700,
                    "text": f"Synthetic sentence {count} in an isolated recording.",
                    "isFinal": True,
                }
            )
            count += 1
        store.add_segments(MEETING_ID, segments)
        tracing = sequence == minutes * 2 - 1
        if tracing:
            tracemalloc.start()
        before = conn.total_changes
        start = time.perf_counter_ns()
        cpu = time.process_time_ns()
        for source in SOURCES:
            store.add_audio_chunk(
                MEETING_ID,
                source=source,
                sequence=sequence,
                relative_path=f"{source}-{sequence}.wav",
                started_at_ms=end - 30_000,
                ended_at_ms=end,
                sha256=f"{sequence:064x}",
            )
        # Allocation tracing is deliberately excluded from the timings.
        if tracing:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        else:
            cpu_ns += time.process_time_ns() - cpu
            elapsed.append((time.perf_counter_ns() - start) / 1e6)
        changes += conn.total_changes - before
    rows = conn.execute(
        """SELECT sequence,segment_count,snapshot_sha256,frontiers_json
           FROM meeting_transcript_checkpoints WHERE meeting_id=? ORDER BY sequence""",
        (MEETING_ID,),
    ).fetchall()
    if len(rows) != minutes * 2 or rows[-1]["segment_count"] != count:
        raise RuntimeError("Checkpoint coverage changed")
    digest = hashlib.sha256(json.dumps([tuple(row) for row in rows]).encode()).hexdigest()
    return {
        "minutes": minutes,
        "segments": count,
        "chunks": len(rows) * 3,
        "row_changes": changes,
        "timed_rotations": len(elapsed),
        "cpu_ms": round(cpu_ns / 1e6, 2),
        "total_ms": round(sum(elapsed), 2),
        "median_ms": round(statistics.median(elapsed), 2),
        "p95_ms": round(sorted(elapsed)[int(len(elapsed) * 0.95)], 2),
        "last_rotation_peak_bytes": peak,
        "snapshot_digest": digest,
    }


class _Pipe(io.RawIOBase):
    """Count underlying reads from complete packets without adding pipe latency."""

    def __init__(self, packets: bytes):
        self.data = memoryview(packets)
        self.offset = 0
        self.reads = 0

    def readable(self):
        return True

    def readinto(self, dest):
        self.reads += 1
        size = min(len(dest), len(self.data) - self.offset, 356)
        dest[:size] = self.data[self.offset : self.offset + size]
        self.offset += size
        return size


def _packets(track: int) -> bytes:
    frames = bytearray()
    for i in range(3000):
        payload = ((i + 1) * track).to_bytes(2, "little") * 160
        header = AudioFrameHeader(len(payload), i, i * 10_000, 160, 1)
        frames.extend(encode_audio_frame(header, payload))
    terminal = AudioFrameHeader(0, 3000, 30_000_000, 0, 1, AUDIO_FRAME_FLAG_END_OF_STREAM)
    frames.extend(terminal.encode())
    return bytes(frames)


def capture(store: MeetingStore, root: Path) -> dict:
    """Five timed runs and a separate allocation trace, with actual WAV and SQLite writes."""
    streams = {source: _packets(i) for i, source in enumerate(SOURCES, 1)}
    sources = [{"source": source, "framePipe": source} for source in SOURCES]
    results = []
    digests = set()
    for attempt in range(6):
        meeting_id = store.create(MeetingCreate(title="Synthetic", consent_confirmed=True))["id"]
        pipes = {key: _Pipe(stream) for key, stream in streams.items()}

        def reader(path, _mode, *, buffering, pipes=pipes):
            return io.BufferedReader(pipes[path], buffering) if buffering else pipes[path]

        recorder = MeetingAudioRecorder(meeting_id, root, store, reader_factory=reader)
        if attempt == 5:
            tracemalloc.start()
        start = time.perf_counter_ns()
        cpu = time.process_time_ns()
        recorder.start(sources)
        for thread in recorder._threads:
            thread.join(10)
        state = recorder.stop()
        cpu_ms = (time.process_time_ns() - cpu) / 1e6
        elapsed_ms = (time.perf_counter_ns() - start) / 1e6
        if attempt == 5:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        else:
            results.append((cpu_ms, elapsed_ms))
        rows = store.audio_chunks(meeting_id)
        if len(rows) != 3 or any(s["audioFrames"] != 480_000 or s["errorCode"] for s in state.values()):
            raise RuntimeError("Audio coverage changed")
        checksums = {}
        for row in rows:
            checksum = hashlib.sha256((root / row["relativePath"]).read_bytes()).hexdigest()
            if row["sha256"] != checksum:
                raise RuntimeError("Audio checksum mismatch")
            checksums[row["source"]] = checksum
        digests.add(hashlib.sha256(json.dumps(checksums, sort_keys=True).encode()).hexdigest())
        store.transition(meeting_id, "discarded")
    if len(digests) != 1:
        raise RuntimeError("Repeated recordings produced different audio")
    return {
        "seconds": 30,
        "audio_packets": 9000,
        "terminal_packets": 3,
        "raw_reads": sum(pipe.reads for pipe in pipes.values()),
        "median_cpu_ms": round(statistics.median(r[0] for r in results), 2),
        "median_elapsed_ms": round(statistics.median(r[1] for r in results), 2),
        "traced_peak_bytes": peak,
        "wav_digest": digests.pop(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, default=120)
    parser.add_argument("--scenario", choices=("checkpoints", "capture"), default="checkpoints")
    args = parser.parse_args()
    if args.minutes < 1:
        parser.error("--minutes must be positive")
    temp = ROOT / "tmp"
    temp.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=temp) as directory:
        database._close_all_connections()
        previous = database._DB_PATH
        database._DB_PATH = Path(directory) / "measure.db"
        try:
            database.init_database()
            store = MeetingStore()
            store.initialize()
            if args.scenario == "capture":
                result = capture(store, Path(directory))
            else:
                store.create(MeetingCreate(title="Synthetic", consent_confirmed=True), meeting_id=MEETING_ID)
                result = checkpoints(store, args.minutes)
            print(json.dumps(result, indent=2))
        finally:
            database._close_all_connections()
            database._DB_PATH = previous


if __name__ == "__main__":
    main()
