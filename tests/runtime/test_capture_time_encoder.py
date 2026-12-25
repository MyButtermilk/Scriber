import asyncio
import os
import subprocess
import sys
import threading
import time

import pytest

from src.runtime import capture_time_encoder
from src.runtime.capture_time_encoder import (
    CaptureTimeEncoderError,
    CaptureTimeFfmpegEncoder,
)


@pytest.mark.asyncio
async def test_capture_time_encoder_fails_closed_on_pcm_format_change():
    encoder = CaptureTimeFfmpegEncoder(
        ["unused-encoder"],
        sample_rate=16000,
        channels=1,
    )

    assert not encoder.offer(b"\0\0", sample_rate=48000, channels=1)
    assert encoder.error_code == "pcmFormatChanged"
    with pytest.raises(CaptureTimeEncoderError, match="pcmFormatChanged"):
        await encoder.finish()


@pytest.mark.asyncio
async def test_capture_time_encoder_queue_overload_never_waits_or_loses_fallback(monkeypatch):
    # Without this the missing program could fail first and hide the overload.
    release = threading.Event()
    monkeypatch.setattr(capture_time_encoder.subprocess, "Popen", lambda *args, **kwargs: release.wait(20) and None)
    encoder = CaptureTimeFfmpegEncoder(
        ["unused-encoder"],
        sample_rate=16000,
        channels=1,
        queue_capacity=1,
        queued_pcm_limit=4,
    )

    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    assert not encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    assert encoder.error_code == "boundedQueueOverflow"
    with pytest.raises(CaptureTimeEncoderError, match="boundedQueueOverflow"):
        # The launch still hangs. The fallback must not wait for it.
        await asyncio.wait_for(encoder.finish(), 5.0)
    release.set()


_ECHO = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"


def _encoder(script=_ECHO, **options):
    command = [sys.executable, "-I", "-S", "-c", script]
    return CaptureTimeFfmpegEncoder(command, sample_rate=16000, channels=1, **options)


def _impatient_encoder(script):
    """For work that never ends by itself, so a wait below the product minimum proves the same."""
    encoder = _encoder(script)
    encoder._finish_timeout_seconds = 0.1
    return encoder


@pytest.mark.asyncio
async def test_slow_process_launch_never_holds_the_event_loop_or_loses_pcm(monkeypatch):
    release = threading.Event()
    launched_on = []

    def slow_launch(*args, **kwargs):
        launched_on.append(threading.current_thread())
        assert release.wait(20)
        return popen(*args, **kwargs)

    popen = subprocess.Popen
    monkeypatch.setattr(capture_time_encoder.subprocess, "Popen", slow_launch)
    encoder = _encoder()
    parts = [bytes([index, 0]) * 160 for index in range(20)]
    for part in parts:
        # A launch on the loop would wait here for the event set below.
        assert encoder.offer(part, sample_rate=16000, channels=1)
        await asyncio.sleep(0)
    release.set()
    with await encoder.finish() as output:
        assert output.read() == b"".join(parts)
    assert launched_on and launched_on[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_abort_during_launch_reaps_the_child(monkeypatch):
    launching, release = threading.Event(), threading.Event()
    children = []

    def slow_launch(*args, **kwargs):
        launching.set()
        assert release.wait(20)
        children.append(popen(*args, **kwargs))
        return children[-1]

    popen = subprocess.Popen
    monkeypatch.setattr(capture_time_encoder.subprocess, "Popen", slow_launch)
    encoder = _encoder("import time; time.sleep(60)")
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    assert await asyncio.to_thread(launching.wait, 20)
    abort = asyncio.create_task(encoder.abort())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(abort, 20)
    assert children[0].returncode is not None
    assert not encoder.offer(b"\0\0", sample_rate=16000, channels=1)


@pytest.mark.asyncio
async def test_close_without_await_kills_a_running_child():
    encoder = _encoder("import time; time.sleep(60)")
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    deadline = time.monotonic() + 20
    while encoder._process is None and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    process = encoder._process
    encoder.close_nowait()
    assert process is not None
    assert await asyncio.to_thread(process.wait, 20) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("script", ["raise SystemExit(3)", "import sys; sys.stdin.buffer.read(); raise SystemExit(3)"])
async def test_failed_child_falls_back_to_the_authoritative_pcm(script):
    encoder = _encoder(script)
    encoder.offer(b"\0\0" * 200_000, sample_rate=16000, channels=1)
    with pytest.raises(CaptureTimeEncoderError):
        await encoder.finish()


@pytest.mark.asyncio
async def test_finish_timeout_stops_the_child():
    encoder = _impatient_encoder("import time; time.sleep(60)")
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    with pytest.raises(CaptureTimeEncoderError, match="FinishTimeout"):
        await encoder.finish()
    process = encoder._process
    assert process is None or await asyncio.to_thread(process.wait, 20) is not None


@pytest.mark.asyncio
async def test_a_stalled_disk_never_holds_the_event_loop_after_the_timeout():
    encoder = _impatient_encoder("import sys, time; print('x', flush=True); time.sleep(60)")
    writing, release, closed = threading.Event(), threading.Event(), threading.Event()

    class StalledFile:
        def write(self, chunk):
            writing.set()
            assert release.wait(20)
            return len(chunk)

        def close(self):
            # A real file waits here for the write that is still running.
            assert release.wait(20)
            closed.set()

    encoder._output.close()
    encoder._output = StalledFile()
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    assert await asyncio.to_thread(writing.wait, 20)
    started = time.monotonic()
    with pytest.raises(CaptureTimeEncoderError, match="FinishTimeout"):
        await encoder.finish()
    assert time.monotonic() - started < 5
    assert not closed.is_set()
    release.set()
    # The encoder thread closes the abandoned file after its last write.
    assert await asyncio.to_thread(closed.wait, 20)


@pytest.mark.asyncio
async def test_finish_timeout_includes_a_launch_that_hangs_and_reaps_the_late_child(monkeypatch):
    release = threading.Event()
    children = []

    def slow_launch(*args, **kwargs):
        assert release.wait(20)
        children.append(popen(*args, **kwargs))
        return children[-1]

    popen = subprocess.Popen
    monkeypatch.setattr(capture_time_encoder.subprocess, "Popen", slow_launch)
    encoder = _impatient_encoder("import time; time.sleep(60)")
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    with pytest.raises(CaptureTimeEncoderError, match="FinishTimeout"):
        await asyncio.wait_for(encoder.finish(), 5)
    release.set()
    await asyncio.to_thread(encoder._runner.result, 20)
    assert children[0].returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["capture-time-ffmpeg-encoder", "capture-time-ffmpeg-output"])
async def test_missing_thread_never_blocks_the_fallback(monkeypatch, name):
    children = []

    def launch(*args, **kwargs):
        children.append(popen(*args, **kwargs))
        return children[-1]

    def start(thread):
        if thread.name == name:
            raise RuntimeError("can't start new thread")
        start_thread(thread)

    popen, start_thread = subprocess.Popen, threading.Thread.start
    monkeypatch.setattr(capture_time_encoder.subprocess, "Popen", launch)
    monkeypatch.setattr(threading.Thread, "start", start)
    encoder = _encoder()
    encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    with pytest.raises(CaptureTimeEncoderError):
        await asyncio.wait_for(encoder.finish(), 20)
    assert all(child.returncode is not None for child in children)


@pytest.mark.asyncio
async def test_missing_program_is_reported_at_finish():
    encoder = CaptureTimeFfmpegEncoder(["scriber-no-such-encoder"], sample_rate=16000, channels=1)
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    with pytest.raises(CaptureTimeEncoderError, match="FileNotFoundError"):
        await encoder.finish()


_COPY_TO_FILE = "import sys; open(sys.argv[1], 'wb').write(sys.stdin.buffer.read())"


@pytest.fixture
def private_temp(monkeypatch, tmp_path):
    monkeypatch.setattr(capture_time_encoder.tempfile, "tempdir", str(tmp_path))
    return tmp_path


@pytest.mark.asyncio
async def test_seekable_output_is_handed_over_open_and_disappears_on_close(private_temp):
    uploads = private_temp / "scriber-capture"
    uploads.mkdir()
    abandoned, recent, notes = (uploads / name for name in ("speech-abcd1234.webm", "speech-abcd1235.mp3", "notes.txt"))
    outside = private_temp / "scriber-capture-meeting-notes.txt"
    for path in (abandoned, recent, notes, outside):
        path.write_bytes(b"old")
    for path in (abandoned, notes, outside):
        os.utime(path, (1, 1))
    old_upload, running_upload, other = (
        uploads / name for name in ("upload-abcd1234", "upload-abcd1235", "upload-notes")
    )
    for path in (old_upload, running_upload, other):
        path.mkdir()
        (path / "capture.wav").write_bytes(b"old")
    for path in (old_upload, other):
        os.utime(path, (1, 1))
    encoder = _encoder(_COPY_TO_FILE, output_suffix=".webm")
    parts = [bytes([index, 0]) * 160 for index in range(20)]
    for part in parts:
        assert encoder.offer(part, sample_rate=16000, channels=1)
    with await encoder.finish() as output:
        assert output.read() == b"".join(parts)
    await asyncio.to_thread(_join_encoder_threads)
    kept = {recent, notes, outside, running_upload / "capture.wav", other / "capture.wav"}
    assert {path for path in private_temp.rglob("*") if path.is_file()} == kept
    assert not old_upload.exists()


@pytest.mark.asyncio
async def test_a_slow_open_of_the_finished_file_never_holds_the_event_loop(private_temp, monkeypatch):
    opened, opening, release = capture_time_encoder._open_then_delete, threading.Event(), threading.Event()
    streams = []

    def slow_open(path):
        opening.set()
        release.wait(20)
        streams.append(opened(path))
        return streams[-1]

    monkeypatch.setattr(capture_time_encoder, "_open_then_delete", slow_open)
    encoder = _encoder(_COPY_TO_FILE, output_suffix=".webm", finish_timeout_seconds=1)
    assert encoder.offer(b"\1\0" * 1600, sample_rate=16000, channels=1)
    started = time.monotonic()
    try:
        with pytest.raises(CaptureTimeEncoderError, match="FinishTimeout"):
            await encoder.finish()
        assert opening.is_set() and time.monotonic() - started < 5
    finally:
        release.set()
    await asyncio.to_thread(_join_encoder_threads)
    assert streams[0].closed
    assert not any(path.is_file() for path in private_temp.rglob("*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["abort", "close_nowait", "failed_child", "empty_output"])
async def test_unused_seekable_output_leaves_no_recorded_speech_behind(private_temp, ending):
    script = {"failed_child": f"{_COPY_TO_FILE}; raise SystemExit(3)", "empty_output": "import sys; sys.stdin.read()"}
    encoder = _encoder(script.get(ending, _COPY_TO_FILE), output_suffix=".webm")
    assert encoder.offer(b"\1\0" * 1600, sample_rate=16000, channels=1)
    if ending == "abort":
        await encoder.abort()
    elif ending == "close_nowait":
        encoder.close_nowait()
    else:
        with pytest.raises(CaptureTimeEncoderError):
            await encoder.finish()
    await asyncio.to_thread(_join_encoder_threads)
    assert not any(path.is_file() for path in private_temp.rglob("*"))


def _join_encoder_threads():
    for thread in threading.enumerate():
        if thread.name.startswith("capture-time-ffmpeg"):
            thread.join(20)
