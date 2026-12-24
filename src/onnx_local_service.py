"""
OnnxLocalSTTService: Pipecat-compatible STT service using local ONNX models.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    StopFrame,
    STTMuteFrame,
    STTUpdateSettingsFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.ai_service import AIService
from pipecat.services.settings import STTSettings, is_given
from pipecat.services.stt_latency import DEFAULT_TTFS_P99
from pipecat.services.stt_service import SegmentedSTTService, STTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from src import cohere_model as cohere
from src.onnx_stt import is_onnx_available, start_model_preload, transcribe_audio_bytes

# A completed chunk is cut in the quietest window of its tail so no word is split.
_CHUNK_SPLIT_WINDOW_SECONDS = 0.1
_CHUNK_SPLIT_SEARCH_MAX_SECONDS = 10.0


def _quietest_split_offset(
    buffer: bytes | bytearray | memoryview, *, sample_rate: int, channels: int, search_seconds: float
) -> int:
    """Return a frame-aligned byte offset inside the quietest window of the buffer tail."""
    frame_bytes = 2 * max(1, channels)
    window_frames = max(1, int(sample_rate * _CHUNK_SPLIT_WINDOW_SECONDS))
    window_bytes = window_frames * frame_bytes
    usable = len(buffer) - len(buffer) % frame_bytes
    windows = min(usable, int(sample_rate * search_seconds) * frame_bytes) // window_bytes
    if windows < 1:
        return usable
    start = usable - windows * window_bytes
    samples = np.frombuffer(buffer, dtype=np.int16, count=windows * window_bytes // 2, offset=start)
    energy = np.square(samples, dtype=np.float32).reshape(windows, -1).mean(axis=1)
    # Of equally quiet windows take the latest, so the chunk stays as long as allowed.
    quietest = windows - 1 - int(np.argmin(energy[::-1]))
    return start + quietest * window_bytes + (window_frames // 2) * frame_bytes


def _language_to_code(language: Language | str | None) -> str:
    if not language:
        return "auto"
    if isinstance(language, Language):
        return str(language).split("-")[0]
    return str(language).strip() or "auto"


class _OnnxRecognition(STTService):
    """Recognition shared by Pipecat's segmented and manual-buffered services."""

    _channels = 1

    def __init__(
        self,
        *,
        model_name: str,
        language: str | None = "auto",
        quantization: str | None = None,
        **kwargs,
    ):
        if not is_onnx_available():
            raise ImportError("onnx-asr library not installed. Install with: pip install onnx-asr[cpu,hub]")

        resolved_language = _language_to_code(language)
        kwargs.setdefault("ttfs_p99_latency", DEFAULT_TTFS_P99)
        super().__init__(
            settings=STTSettings(
                model=model_name,
                language=None if resolved_language == "auto" else resolved_language,
            ),
            **kwargs,
        )
        self._model_name = model_name
        self._language = resolved_language
        self._quantization = quantization or cohere.default_quantization(model_name)
        logger.info("{} initialized (model={}, quantization={})", type(self).__name__, model_name, self._quantization)

    @property
    def _local_settings(self) -> dict[str, str]:
        return {"model": self._model_name, "language": self._language, "quantization": self._quantization}

    async def set_language(self, language: Language | str | None):
        self._language = _language_to_code(language)

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame]:
        try:
            text = await transcribe_audio_bytes(
                audio,
                sample_rate=self.sample_rate,
                model_name=self._model_name,
                language=self._language,
                quantization=self._quantization,
                channels=self._channels,
                use_vad=False,
            )
            text = (text or "").strip()
            if text:
                yield TranscriptionFrame(
                    text=text,
                    user_id=self._user_id,
                    timestamp=time_now_iso8601(),
                    result=None,
                )
        except Exception as exc:
            logger.error("{} error: {}", type(self).__name__, exc)
            yield ErrorFrame(error=f"onnx_local error: {exc}")


class OnnxLocalSTTService(_OnnxRecognition, SegmentedSTTService):
    """Let Pipecat segment speech before local recognition."""


class OnnxLocalBufferedSTTService(_OnnxRecognition):
    """Buffer audio and transcribe on stop for manual start/stop recordings.

    Recordings longer than ``max_buffer_secs`` are transcribed in completed
    chunks, so no recorded speech is dropped. With ``one_result`` the chunks stay
    an internal matter: stop delivers one joined text, or one error and no text.
    """

    def __init__(
        self,
        *,
        model_name: str,
        language: str | None = "auto",
        quantization: str | None = None,
        sample_rate: int = 16000,
        channels: int = 1,
        max_buffer_secs: int = 300,
        one_result: bool = False,
        **kwargs,
    ):
        super().__init__(
            model_name=model_name, language=language, quantization=quantization, sample_rate=sample_rate, **kwargs
        )
        self._buffer = bytearray()
        self._one_result = one_result
        self._results: list[TranscriptionFrame] = []
        self._failure: ErrorFrame | None = None
        self._channels = max(1, int(channels or 1))
        self._max_buffer_secs = max(5, int(max_buffer_secs))
        self._max_buffer_bytes = 0
        self._min_flush_secs = 0.2
        self._skip_terminal_transcription = False
        self._model_preload = None

    async def start(self, frame):
        await super().start(frame)
        self._max_buffer_bytes = int(self.sample_rate * self._channels * 2 * self._max_buffer_secs)
        self._reset_buffer()
        self._skip_terminal_transcription = False
        # Load the model while the user speaks instead of after stop.
        try:
            self._model_preload = start_model_preload(self._model_name, self._quantization)
        except RuntimeError as exc:
            logger.debug("ONNX model preload unavailable (error_type={})", type(exc).__name__)

    def _reset_buffer(self) -> None:
        self._buffer.clear()
        self._results.clear()
        self._failure = None

    async def process_audio_frame(self, frame: AudioRawFrame, direction: FrameDirection):
        if self._muted:
            return

        self._user_id = getattr(frame, "user_id", "")
        if not frame.audio:
            return

        channels = max(1, int(frame.num_channels or self._channels))
        if channels != self._channels:
            await self._flush_buffer()
            self._channels = channels
            self._max_buffer_bytes = self.sample_rate * channels * 2 * self._max_buffer_secs

        # A file transport can deliver many chunks in one frame. Keep at most
        # one model window plus enough PCM for a valid final utterance.
        remaining = memoryview(frame.audio)
        while remaining:
            limit = self._max_buffer_bytes
            take = limit + self._min_flush_bytes - len(self._buffer) if limit else len(remaining)
            self._buffer.extend(remaining[:take])
            remaining = remaining[take:]
            if limit and len(self._buffer) > limit:
                await self._flush_completed_chunk()

    @property
    def _min_flush_bytes(self) -> int:
        return max(1, int(self.sample_rate * self._min_flush_secs)) * self._channels * 2

    async def _flush_completed_chunk(self) -> None:
        # A split too near the end would leave a tail shorter than the
        # standalone minimum, which the terminal flush would discard.
        boundary = min(self._max_buffer_bytes, len(self._buffer) - self._min_flush_bytes)
        with memoryview(self._buffer) as samples:
            cut = _quietest_split_offset(
                samples[:boundary],
                sample_rate=self.sample_rate,
                channels=self._channels,
                search_seconds=min(_CHUNK_SPLIT_SEARCH_MAX_SECONDS, self._max_buffer_secs / 3),
            )
            audio_bytes = bytes(samples[:cut])
        del self._buffer[:cut]
        await self._transcribe_chunk(audio_bytes)

    async def _flush_buffer(self):
        audio_bytes = bytes(self._buffer)
        self._buffer.clear()
        await self._transcribe_chunk(audio_bytes)

    async def _transcribe_chunk(self, audio_bytes: bytes) -> None:
        if self._muted or not audio_bytes:
            return
        if len(audio_bytes) < self._min_flush_bytes:
            logger.debug("OnnxLocal buffered audio too short to transcribe")
            return
        if not self._one_result:
            await self.process_generator(self.run_stt(audio_bytes))
            return
        if self._failure is not None:
            return
        async for frame in self.run_stt(audio_bytes):
            if isinstance(frame, ErrorFrame):
                self._failure = frame
            elif isinstance(frame, TranscriptionFrame):
                self._results.append(frame)

    async def _deliver_result(self) -> None:
        """Hand over the whole recording at once.

        Two chunks can hold the same words, and consumers drop a repeated final.
        A part of the text must not be inserted when another part has failed.
        """
        results, failure = self._results.copy(), self._failure
        self._reset_buffer()
        if failure is not None:
            await self.push_error_frame(failure)
        elif results:
            results[-1].text = " ".join(frame.text for frame in results)
            await self.push_frame(results[-1])

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        # Keep terminal frames under this service's control so buffered audio is
        # transcribed before EndFrame reaches downstream processors. AIService
        # owns the Pipecat lifecycle; STTService would also forward frames.
        await AIService.process_frame(self, frame, direction)

        if isinstance(frame, AudioRawFrame):
            await self.process_audio_frame(frame, direction)
            if self._audio_passthrough:
                await self.push_frame(frame, direction)
            return

        if isinstance(frame, STTUpdateSettingsFrame):
            if frame.service is not None and frame.service is not self:
                await self.push_frame(frame, direction)
                return
            if frame.delta is not None:
                await self._update_settings(frame.delta)
                if is_given(frame.delta.language):
                    await self.set_language(frame.delta.language)
                if is_given(frame.delta.model) and frame.delta.model:
                    self._model_name = str(frame.delta.model)
                    self._quantization = cohere.default_quantization(self._model_name, self._quantization)
            return
        if isinstance(frame, STTMuteFrame):
            self._muted = frame.mute
            return

        if isinstance(frame, CancelFrame) or (
            isinstance(frame, (StopFrame, EndFrame)) and self._skip_terminal_transcription
        ):
            # Cancelled and aborted sessions discard their PCM without running
            # inference, like the other buffered providers.
            self._reset_buffer()
        elif isinstance(frame, (StopFrame, EndFrame)):
            await self._flush_buffer()
            await self._deliver_result()

        await self.push_frame(frame, direction)
