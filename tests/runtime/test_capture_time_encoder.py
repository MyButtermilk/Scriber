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
async def test_capture_time_encoder_queue_overload_never_waits_or_loses_fallback():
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
        await encoder.finish()


_ECHO = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"


def _encoder(script=_ECHO, **options):
    return CaptureTimeFfmpegEncoder([sys.executable, "-I", "-c", script], sample_rate=16000, channels=1, **options)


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
    encoder = _encoder("import time; time.sleep(60)", finish_timeout_seconds=1)
    assert encoder.offer(b"\0\0", sample_rate=16000, channels=1)
    with pytest.raises(CaptureTimeEncoderError, match="FinishTimeout"):
        await encoder.finish()
    assert encoder._process is None or encoder._process.returncode is not None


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
    abandoned, recent, foreign = (private_temp / name for name in ("scriber-capture-a", "scriber-capture-b", "other"))
    for path in (abandoned, recent, foreign):
        path.write_bytes(b"old")
    for path in (abandoned, foreign):
        os.utime(path, (1, 1))
    encoder = _encoder(_COPY_TO_FILE, output_suffix=".webm")
    parts = [bytes([index, 0]) * 160 for index in range(20)]
    for part in parts:
        assert encoder.offer(part, sample_rate=16000, channels=1)
    with await encoder.finish() as output:
        assert output.read() == b"".join(parts)
    await asyncio.to_thread(_join_encoder_threads)
    assert set(private_temp.iterdir()) == {recent, foreign}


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
    assert not list(private_temp.iterdir())


def _join_encoder_threads():
    for thread in threading.enumerate():
        if thread.name.startswith("capture-time-ffmpeg"):
            thread.join(20)
