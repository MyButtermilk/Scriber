"""Bounded capture-time FFmpeg encoder used by buffered STT controls.

The authoritative PCM spool remains owned by the caller.  This helper only
maintains a best-effort encoded candidate: enqueueing never waits, overload or
local encoder failure invalidates the candidate, and the caller can still
encode the authoritative PCM after Stop before making a provider request.

FFmpeg starts at the first PCM block, just as the recording becomes visible.
Creating a process can hold its caller for more than 100 ms under endpoint
protection, so one thread per recording owns the launch and the pipes. The
event loop only appends to a queue.

Nobody waits for that thread without a limit. A candidate that is late or
invalid is given up at once, and its thread stops and reaps the process, also
when the launch itself returns only later.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from pathlib import Path
from typing import IO

from loguru import logger

from src.runtime.subprocess_utils import hidden_subprocess_kwargs


class CaptureTimeEncoderError(RuntimeError):
    """The local capture-time candidate could not be completed safely."""


_TEMPORARY_DIRECTORY = "scriber-capture"
# Only names that tempfile created here. Anything else is not ours to delete.
_TEMPORARY_NAME = re.compile(r"speech-[a-z0-9_]{8}\.(?:mp3|webm)")
_UPLOAD_DIRECTORY_PREFIX = "upload-"
_UPLOAD_DIRECTORY_NAME = re.compile(_UPLOAD_DIRECTORY_PREFIX + r"[a-z0-9_]{8}")
_ABANDONED_AFTER_SECONDS = 3600.0

# After Stop only the tail is left to encode. The user waits for the text, so a
# stalled encoder may use only a small part of the shortest stop budget.
_FINISH_TIMEOUT_SECONDS = 3.0
_REAP_TIMEOUT_SECONDS = 1.0


def _temporary_directory() -> Path:
    return Path(tempfile.gettempdir()) / _TEMPORARY_DIRECTORY


def temporary_upload_directory() -> tempfile.TemporaryDirectory[str]:
    """Create the directory for the files of one upload, where leftovers are found again."""
    parent = _temporary_directory()
    parent.mkdir(exist_ok=True)
    # A scanner can hold a file open for a moment. That must not turn the
    # provider's finished answer into an error.
    return tempfile.TemporaryDirectory(prefix=_UPLOAD_DIRECTORY_PREFIX, dir=parent, ignore_cleanup_errors=True)


def remove_abandoned_uploads() -> None:
    """Delete encoded speech that a killed backend could not remove itself."""
    oldest = time.time() - _ABANDONED_AFTER_SECONDS
    with contextlib.suppress(OSError):
        for path in _temporary_directory().iterdir():
            # Windows also refuses to delete the file of a running encoder.
            with contextlib.suppress(OSError):
                if path.is_symlink() or path.is_junction() or path.stat().st_mtime >= oldest:
                    continue
                if _TEMPORARY_NAME.fullmatch(path.name) and path.is_file():
                    path.unlink()
                elif _UPLOAD_DIRECTORY_NAME.fullmatch(path.name) and path.is_dir():
                    for leftover in path.iterdir():
                        leftover.unlink()
                    path.rmdir()


def _open_then_delete(path: str) -> IO[bytes]:
    """Open a finished temporary file that disappears when it is closed."""
    temporary = getattr(os, "O_TEMPORARY", 0)
    stream = open(path, "rb", opener=lambda name, flags: os.open(name, flags | temporary))  # noqa: SIM115
    if not temporary:
        os.unlink(path)
    return stream


class CaptureTimeFfmpegEncoder:
    """Feed one FFmpeg encoder through a bounded, non-blocking PCM queue.

    FFmpeg writes to its standard output. A container that needs a seekable
    target instead names an ``output_suffix``: the encoder then appends the path
    of its own temporary file to the command and hands over that open file.
    """

    _SENTINEL = None

    def __init__(
        self,
        command: Sequence[str],
        *,
        sample_rate: int,
        channels: int,
        queue_capacity: int = 128,
        queued_pcm_limit: int = 4 * 1024 * 1024,
        output_memory_limit: int = 10 * 1024 * 1024,
        finish_timeout_seconds: float = _FINISH_TIMEOUT_SECONDS,
        output_suffix: str | None = None,
    ) -> None:
        if not command:
            raise ValueError("capture-time encoder command must not be empty")
        if sample_rate <= 0 or channels <= 0:
            raise ValueError("capture-time encoder PCM format must be positive")
        if queue_capacity <= 0 or queued_pcm_limit <= 0:
            raise ValueError("capture-time encoder queue bounds must be positive")

        self._command = tuple(str(part) for part in command)
        self._sample_rate = int(sample_rate)
        self._channels = int(channels)
        # offer() enforces both bounds, so neither side ever waits for space.
        self._queue: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._queue_capacity = int(queue_capacity)
        self._queued_pcm_limit = int(queued_pcm_limit)
        self._queued_chunks = 0
        self._queued_pcm_bytes = 0
        self._finish_timeout_seconds = min(
            120.0,
            max(1.0, float(finish_timeout_seconds)),
        )
        self._output_suffix = output_suffix
        # The encoder owns its output until finish() transfers or abort() closes it.
        self._output: IO[bytes] | None = None
        if output_suffix is None:
            self._output = tempfile.SpooledTemporaryFile(  # noqa: SIM115
                max_size=max(1, int(output_memory_limit)),
                mode="w+b",
            )
        # Guards the queue counters, the process handle, the stop flag and the
        # ownership of the output. Never held during file work.
        self._lock = threading.Lock()
        self._process: subprocess.Popen[bytes] | None = None
        self._stopped = False
        # While the encoder thread runs, only it may close the output. A slow
        # disk could otherwise hold the file, and with it the event loop.
        self._thread_owns_output = False
        self._runner: Future[None] | None = None
        self._accepting = True
        self._finished = False
        self._error_code: str | None = None

    @property
    def pcm_format(self) -> tuple[int, int]:
        return self._sample_rate, self._channels

    @property
    def valid(self) -> bool:
        return self._accepting and self._error_code is None

    @property
    def error_code(self) -> str | None:
        return self._error_code

    def offer(self, pcm: bytes, *, sample_rate: int, channels: int) -> bool:
        """Offer PCM without waiting; ``False`` leaves the caller's PCM intact."""

        if not self._accepting or self._finished or self._error_code is not None:
            return False
        if (int(sample_rate), int(channels)) != self.pcm_format:
            self._invalidate("pcmFormatChanged")
            return False
        if not pcm:
            return True
        if len(pcm) % (2 * self._channels) != 0:
            self._invalidate("pcmFrameMisaligned")
            return False
        with self._lock:
            overflow = (
                self._queued_chunks >= self._queue_capacity
                or self._queued_pcm_bytes + len(pcm) > self._queued_pcm_limit
            )
            if not overflow:
                self._queued_chunks += 1
                self._queued_pcm_bytes += len(pcm)
        if overflow:
            self._invalidate("boundedQueueOverflow")
            return False

        self._queue.put(pcm)
        if self._runner is None:
            runner: Future[None] = Future()
            runner.set_running_or_notify_cancel()
            self._thread_owns_output = True
            try:
                threading.Thread(
                    target=self._run,
                    args=(runner,),
                    name="capture-time-ffmpeg-encoder",
                    daemon=True,
                ).start()
            except RuntimeError, MemoryError:
                self._thread_owns_output = False
                self._invalidate("encoderThreadUnavailable")
                return False
            self._runner = runner
        return True

    async def finish(self) -> IO[bytes]:
        """Flush the small encoder tail and transfer the encoded output."""

        self._accepting = False
        if self._error_code is not None:
            self.close_nowait()
            raise CaptureTimeEncoderError(self._error_code)
        if self._finished:
            raise CaptureTimeEncoderError("capture-time encoder already finalized")
        runner = self._runner
        if runner is None:
            self.close_nowait()
            raise CaptureTimeEncoderError("capture-time encoder received no PCM")

        self._queue.put(self._SENTINEL)
        try:
            await asyncio.wait_for(asyncio.wrap_future(runner), timeout=self._finish_timeout_seconds)
        except TimeoutError:
            self._error_code = "captureTimeEncoderFinishTimeout"
            self.close_nowait()
            raise CaptureTimeEncoderError(self._error_code) from None
        except asyncio.CancelledError:
            self.close_nowait()
            raise

        if self._error_code is not None:
            self.close_nowait()
            raise CaptureTimeEncoderError(self._error_code)
        output = self._output
        if output is None:
            self.close_nowait()
            raise CaptureTimeEncoderError("capture-time encoder output unavailable")
        output.seek(0, 2)
        if output.tell() <= 0:
            self.close_nowait()
            raise CaptureTimeEncoderError("capture-time encoder output empty")
        output.seek(0)
        self._output = None
        self._finished = True
        return output

    async def abort(self) -> None:
        """Give the candidate up and allow its thread a moment to reap the process."""

        self.close_nowait()
        if self._runner is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.wrap_future(self._runner), timeout=_REAP_TIMEOUT_SECONDS)

    def close_nowait(self) -> None:
        """Give the candidate up. Its thread stops and reaps the process."""

        self._accepting = False
        with self._lock:
            # A launch still in progress sees this flag and kills its own child.
            self._stopped = True
            thread_closes_output = self._thread_owns_output
            process = self._process
            if process is not None:
                with contextlib.suppress(OSError):
                    process.kill()
        self._queue.put(self._SENTINEL)
        if not thread_closes_output:
            self._close_output()
        self._finished = True

    def _invalidate(self, code: str) -> None:
        if self._error_code is None:
            self._error_code = code
        self.close_nowait()

    def _close_output(self) -> None:
        output = self._output
        self._output = None
        if output is not None:
            with contextlib.suppress(Exception):
                output.close()

    def _run(self, runner: Future[None]) -> None:
        try:
            if self._output_suffix is None:
                self._encode(self._command)
            else:
                self._encode_to_file(self._output_suffix)
        except Exception as exc:
            if self._error_code is None:
                self._error_code = type(exc).__name__
        finally:
            with self._lock:
                self._thread_owns_output = False
                abandoned = self._stopped
            if abandoned:
                self._close_output()
            runner.set_result(None)
            if self._output_suffix is not None:
                remove_abandoned_uploads()

    def _encode_to_file(self, suffix: str) -> None:
        directory = _temporary_directory()
        directory.mkdir(exist_ok=True)
        descriptor, path = tempfile.mkstemp(prefix="speech-", suffix=suffix, dir=directory)
        handed_over = False
        try:
            os.close(descriptor)
            self._encode((*self._command, path))
            # A slow disk may hold this for long, so it runs without the lock.
            # This thread owns the output and closes it if nobody wants it now.
            self._output = _open_then_delete(path)
            handed_over = True
        finally:
            if not handed_over:
                with contextlib.suppress(OSError):
                    os.unlink(path)

    def _encode(self, command: Sequence[str]) -> None:
        """Own the FFmpeg process on this thread, from launch to reaping."""
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            **hidden_subprocess_kwargs(),
        )
        reader: threading.Thread | None = None
        try:
            with self._lock:
                self._process = process
                if self._stopped:
                    return
            output_thread = threading.Thread(
                target=self._capture_output,
                args=(process,),
                name="capture-time-ffmpeg-output",
                daemon=True,
            )
            output_thread.start()
            reader = output_thread
            assert process.stdin is not None
            while (chunk := self._queue.get()) is not self._SENTINEL:
                with self._lock:
                    self._queued_chunks -= 1
                    self._queued_pcm_bytes -= len(chunk)
                view = memoryview(chunk)
                while view:
                    view = view[process.stdin.write(view) :]
            process.stdin.close()
            reader.join()
            if process.wait() != 0:
                raise CaptureTimeEncoderError("capture-time encoder exited nonzero")
        finally:
            with contextlib.suppress(OSError):
                process.kill()
            if reader is not None:
                reader.join()
            for pipe in (process.stdin, process.stdout):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()
            process.wait()

    def _capture_output(self, process: subprocess.Popen[bytes]) -> None:
        assert process.stdout is not None
        try:
            while chunk := process.stdout.read(64 * 1024):
                output = self._output
                if output is None or self._stopped:
                    raise CaptureTimeEncoderError("capture-time encoder output closed")
                output.write(chunk)
        except Exception as exc:
            if self._error_code is None:
                self._error_code = type(exc).__name__
            # FFmpeg would otherwise block on a full pipe and stop reading PCM.
            with contextlib.suppress(OSError):
                process.kill()


class CaptureTimeUpload:
    """The upload of one dictation, encoded while the user speaks.

    The caller keeps the authoritative PCM. Any local problem only drops this
    copy for the current recording, and the caller encodes its PCM after stop.
    ``command`` returns FFmpeg's arguments for a sample rate and channel count,
    without the output path, or ``None`` when no FFmpeg is installed.
    """

    def __init__(self, provider: str, command: Callable[[int, int], Sequence[str] | None], *, suffix: str) -> None:
        self._provider = provider
        self._command = command
        self._suffix = suffix
        self._encoder: CaptureTimeFfmpegEncoder | None = None
        self._available = True

    def offer(self, pcm: bytes, *, sample_rate: int, channels: int) -> None:
        if not self._available or not pcm:
            return
        try:
            if self._encoder is None:
                command = self._command(sample_rate, channels)
                if command is None:
                    self._available = False
                    return
                self._encoder = CaptureTimeFfmpegEncoder(
                    command,
                    sample_rate=sample_rate,
                    channels=channels,
                    finish_timeout_seconds=_FINISH_TIMEOUT_SECONDS,
                    output_suffix=self._suffix,
                )
            self._available = self._encoder.offer(pcm, sample_rate=sample_rate, channels=channels)
            problem = self._encoder.error_code
        except Exception as exc:
            self._available, problem = False, type(exc).__name__
        if not self._available:
            # What was encoded so far would look like a complete recording.
            encoder, self._encoder = self._encoder, None
            if encoder is not None:
                encoder.close_nowait()
            logger.warning("{} capture-time upload unavailable ({}); encoding after stop", self._provider, problem)

    async def finish(self) -> IO[bytes] | None:
        """Hand over the complete encoded recording, or ``None`` to encode the PCM."""
        encoder, self._encoder = self._encoder, None
        if encoder is None:
            return None
        try:
            return await encoder.finish()
        except (CaptureTimeEncoderError, OSError) as exc:
            encoder.close_nowait()
            reason = str(exc) if isinstance(exc, CaptureTimeEncoderError) else type(exc).__name__
            logger.warning("{} capture-time upload failed ({}); encoding after stop", self._provider, reason)
            return None

    def reset(self) -> None:
        """Drop the current recording and accept the next one."""
        encoder, self._encoder = self._encoder, None
        self._available = True
        if encoder is not None:
            encoder.close_nowait()
