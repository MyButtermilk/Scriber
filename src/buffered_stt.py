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

from src.core.provider_errors import provider_user_error
from src.runtime.audio_spool import (
    append_pcm_frame,
    close_pcm_spool,
    create_pcm_spool,
    finalize_reserved_wav,
    pcm_stream_to_wav,
)
from src.runtime.provider_progress import report_progress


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

    def _client(self) -> AbstractAsyncContextManager[aiohttp.ClientSession]:
        """Borrow an injected session or close only the one we create."""
        return nullcontext(self._session) if self._session is not None else aiohttp.ClientSession()

    def _reset_buffer(self) -> None:
        close_pcm_spool(self._buffer)
        self._buffer = create_pcm_spool(reserve_wav_header=True)
        self._buffer_size = 0

    def __del__(self) -> None:
        close_pcm_spool(getattr(self, "_buffer", None))

    async def _append_audio(self, frame: AudioRawFrame, direction: FrameDirection) -> None:
        self._sample_rate = int(frame.sample_rate or self._sample_rate)
        self._channels = max(1, int(frame.num_channels or self._channels))
        self._buffer_size = await append_pcm_frame(
            self._buffer, self._buffer_size, frame.audio, reserved_wav_header=True
        )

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
        with closing(await self._open_wav()) as wav:
            text = (await self._transcribe_wav(wav)).strip()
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
