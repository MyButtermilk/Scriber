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
import queue
import subprocess
import tempfile
import threading
from collections.abc import Sequence
from concurrent.futures import Future

from src.runtime.subprocess_utils import hidden_subprocess_kwargs


class CaptureTimeEncoderError(RuntimeError):
    """The local capture-time candidate could not be completed safely."""


# After Stop only the tail is left to encode. The user waits for the text, so a
# stalled encoder may use only a small part of the shortest stop budget.
_FINISH_TIMEOUT_SECONDS = 3.0
_REAP_TIMEOUT_SECONDS = 1.0


class CaptureTimeFfmpegEncoder:
    """Feed one FFmpeg encoder through a bounded, non-blocking PCM queue."""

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
        # The encoder owns this spool until finish() transfers or abort() closes it.
        output = tempfile.SpooledTemporaryFile(  # noqa: SIM115
            max_size=max(1, int(output_memory_limit)),
            mode="w+b",
        )
        self._output: tempfile.SpooledTemporaryFile[bytes] | None = output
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

    async def finish(self) -> tempfile.SpooledTemporaryFile[bytes]:
        """Flush the small encoder tail and transfer the encoded spool."""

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
            self._encode()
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

    def _encode(self) -> None:
        """Own the FFmpeg process on this thread, from launch to reaping."""
        process = subprocess.Popen(
            self._command,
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
