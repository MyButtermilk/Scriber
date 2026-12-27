"""Lifecycle shared by Pipecat adapters that submit one WAV on normal stop."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, closing, nullcontext
from typing import IO

import aiohttp
from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    StopFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.time import time_now_iso8601

from src.audio_prepare import CapturedMp3
from src.core.provider_errors import provider_user_error
from src.runtime.audio_spool import (
    append_pcm_frame,
    close_pcm_spool,
    create_pcm_spool,
    finalize_reserved_wav,
    pcm_stream_to_wav,
)
from src.runtime.capture_time_encoder import CaptureTimeUpload
from src.runtime.ffmpeg_commands import mp3_capture_args
from src.runtime.media_tools import find_media_tool
from src.runtime.provider_progress import report_progress
from src.runtime.task_supervisor import AsyncTaskSupervisor


def _mp3_capture_command(sample_rate: int, channels: int) -> list[str] | None:
    ffmpeg = find_media_tool("ffmpeg")
    return mp3_capture_args(ffmpeg, sample_rate=sample_rate, channels=channels) if ffmpeg else None


class BufferedWavProcessor(FrameProcessor):
    """Own the live PCM spool. Provider adapters own request and response formats."""

    provider_name: str
    marks_final = False
    _skip_terminal_transcription = False

    def __init__(
        self,
        *,
        session: aiohttp.ClientSession | None,
        on_progress: Callable[[str], None] | None,
    ) -> None:
        super().__init__()
        self._session = session
        self._on_progress = on_progress
        self._sample_rate = 16_000
        self._channels = 1
        self._buffer = create_pcm_spool(reserve_wav_header=True)
        self._buffer_size = 0
        self._capture_upload: CaptureTimeUpload | None = None
        self._captured_mp3: CapturedMp3 | None = None
        self._cleanup_tasks: AsyncTaskSupervisor | None = None

    def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None) -> None:
        """Keep work off the user's wait between stop and text.

        Encode the MP3 upload while the user speaks. ``cleanup_tasks`` deletes the
        provider's copies after the text; its owner must drain it before it closes
        the session.
        """
        # A session created by _client() closes at the end of this recording.
        self._cleanup_tasks = cleanup_tasks if self._session is not None else None
        if self._uploads_prepared_audio():
            self._capture_upload = CaptureTimeUpload(self.provider_name, _mp3_capture_command, suffix=".mp3")

    def _uploads_prepared_audio(self) -> bool:
        """Whether this adapter sends what ``prepare_provider_wav_stream`` yields."""
        return True

    def _client(self) -> AbstractAsyncContextManager[aiohttp.ClientSession]:
        """Borrow an injected session or close only the one we create."""
        return nullcontext(self._session) if self._session is not None else aiohttp.ClientSession()

    def _reset_buffer(self) -> None:
        if self._capture_upload is not None:
            self._capture_upload.reset()
        close_pcm_spool(self._buffer)
        self._buffer = create_pcm_spool(reserve_wav_header=True)
        self._buffer_size = 0

    def __del__(self) -> None:
        if (upload := getattr(self, "_capture_upload", None)) is not None:
            upload.reset()
        close_pcm_spool(getattr(self, "_buffer", None))

    async def _append_audio(self, frame: AudioRawFrame, direction: FrameDirection) -> None:
        self._sample_rate = int(frame.sample_rate or self._sample_rate)
        self._channels = max(1, int(frame.num_channels or self._channels))
        self._buffer_size = await append_pcm_frame(
            self._buffer, self._buffer_size, frame.audio, reserved_wav_header=True
        )
        if self._capture_upload is not None:
            self._capture_upload.offer(frame.audio, sample_rate=self._sample_rate, channels=self._channels)

    async def _open_wav(self) -> IO[bytes]:
        return await finalize_reserved_wav(self._buffer, self._sample_rate, self._channels, self._buffer_size)

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        raise NotImplementedError

    async def _transcribe_bytes(self, audio_bytes: bytes) -> str:
        wav = await asyncio.to_thread(pcm_stream_to_wav, io.BytesIO(audio_bytes), self._sample_rate, self._channels)
        with closing(wav):
            return await self._transcribe_wav(wav)

    async def _finish(self, frame: Frame, direction: FrameDirection) -> None:
        if self._skip_terminal_transcription:
            logger.info("{} async: skipping terminal transcription for silent recording", self.provider_name)
            return
        if not self._buffer_size or isinstance(frame, CancelFrame):
            return

        report_progress(self._on_progress, "Transcribing...")
        encoded = await self._capture_upload.finish() if self._capture_upload is not None else None
        try:
            if encoded is not None:
                samples = self._buffer_size // (2 * self._channels)
                self._captured_mp3 = CapturedMp3(encoded, max(1, round(samples * 1000 / self._sample_rate)))
            with closing(await self._open_wav()) as wav:
                text = (await self._transcribe_wav(wav)).strip()
        finally:
            self._captured_mp3 = None
            # The text is here or a paid request has failed. Nothing local may change that.
            close_pcm_spool(encoded)
        if text:
            await self.push_frame(
                TranscriptionFrame(text=text, user_id="user", timestamp=time_now_iso8601(), finalized=self.marks_final),
                direction,
            )

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, AudioRawFrame) and frame.audio:
            await self._append_audio(frame, direction)
        elif isinstance(frame, (EndFrame, StopFrame, CancelFrame)):
            try:
                await self._finish(frame, direction)
            except Exception as exc:
                info = provider_user_error(self.provider_name, exc)
                logger.error(
                    "{} async transcription failed (error_type={}, code={})",
                    self.provider_name,
                    type(exc).__name__,
                    info.code or "unknown",
                )
                await self.push_frame(ErrorFrame(error=f"{self.provider_name} async error: {info.message}"), direction)
            finally:
                self._reset_buffer()
        await self.push_frame(frame, direction)
