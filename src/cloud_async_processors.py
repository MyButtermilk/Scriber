"""Pipecat FrameProcessor adapters for buffered async/batch cloud STT providers."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from typing import Any, BinaryIO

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
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from src import cloud_async_stt as _stt
from src.audio_prepare import prepare_provider_wav_stream
from src.cloud_async_stt import (
    OPENROUTER_MAI_TRANSCRIBE_MODEL,
    _report_progress,
    deepgram_transcript_payload_to_text,
    gemini_transcript_payload_to_text,
    openai_transcript_payload_to_text,
    speechmatics_transcript_payload_to_text,
    transcribe_openrouter_file,
)
from src.config import Config
from src.core.provider_audio_formats import (
    speechmatics_batch_endpoint_is_custom,
)
from src.core.provider_errors import provider_user_error
from src.gladia_stt import gladia_transcript_payload_to_text
from src.runtime.audio_spool import (
    append_pcm_frame,
    close_pcm_spool,
    create_pcm_spool,
)
from src.runtime.audio_spool import (
    pcm_stream_to_wav as _pcm_stream_to_wav,
)


class _BufferedAsyncProcessor(FrameProcessor):
    provider_name = "cloud"

    def __init__(
        self,
        *,
        session: aiohttp.ClientSession | None,
        on_progress: Callable[[str], None] | None,
        diarize: bool,
    ) -> None:
        super().__init__()
        self._session = session
        self._on_progress = on_progress
        self._diarize = bool(diarize)
        self._buffer = self._create_buffer()
        self._buffer_size = 0
        self._sample_rate = 16000
        self._channels = 1
        self._capture_wav_artifact = None
        self._capture_wav_adoption_open = True
        self._audio_preparation_implementation: str | None = None

    def _create_buffer(self):
        return create_pcm_spool(reserve_wav_header=True)

    def _reset_buffer(self) -> None:
        close_pcm_spool(getattr(self, "_buffer", None))
        self._buffer = self._create_buffer()
        self._buffer_size = 0

    def __del__(self) -> None:
        close_pcm_spool(getattr(self, "_buffer", None))
        artifact = getattr(self, "_capture_wav_artifact", None)
        if artifact is not None:
            try:
                artifact.release()
            except Exception as exc:
                logger.debug("Capture WAV artifact finalizer failed: {}", type(exc).__name__)

    def adopt_capture_wav_artifact(self, artifact: Any) -> bool:
        """Accept the single Tauri lease before the terminal provider upload."""

        if artifact is None or not self._capture_wav_adoption_open or self._capture_wav_artifact is not None:
            return False
        if (
            not callable(getattr(artifact, "matches_pcm", None))
            or not callable(getattr(artifact, "open_async", None))
            or not callable(getattr(artifact, "release_async", None))
        ):
            return False
        self._capture_wav_artifact = artifact
        return True

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        raise NotImplementedError

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, AudioRawFrame):
            if frame.audio:
                if getattr(frame, "sample_rate", None):
                    self._sample_rate = int(frame.sample_rate or self._sample_rate)
                if getattr(frame, "num_channels", None):
                    self._channels = max(1, int(frame.num_channels or self._channels))
                self._buffer_size = await append_pcm_frame(
                    self._buffer,
                    self._buffer_size,
                    frame.audio,
                )
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (EndFrame, StopFrame, CancelFrame)):
            self._capture_wav_adoption_open = False
            artifact, self._capture_wav_artifact = self._capture_wav_artifact, None
            wav_source = None
            audio_preparation_implementation = "python_reserved_wav_header_v1"
            try:
                if getattr(self, "_skip_terminal_transcription", False):
                    logger.info(f"{self.provider_name} async: skipping terminal transcription for silent recording")
                    self._reset_buffer()
                    await self.push_frame(frame, direction)
                    return
                # Cancellation releases both audio owners without starting an upload.
                if self._buffer_size and not isinstance(frame, CancelFrame):
                    _report_progress(self._on_progress, "Transcribing...")
                    if artifact is not None and artifact.matches_pcm(
                        sample_rate=self._sample_rate,
                        channels=self._channels,
                        pcm_bytes=self._buffer_size,
                    ):
                        try:
                            wav_source = await artifact.open_async()
                            audio_preparation_implementation = "wav_pcm16_file_v1"
                        except (OSError, RuntimeError) as exc:
                            logger.warning(
                                f"{self.provider_name} Rust WAV artifact rejected; "
                                f"using PCM spool fallback ({type(exc).__name__})"
                            )
                    if wav_source is None:
                        wav_source = await asyncio.to_thread(
                            _pcm_stream_to_wav,
                            self._buffer,
                            self._sample_rate,
                            self._channels,
                            reserved_wav_header=True,
                            pcm_size=self._buffer_size,
                        )
                    self._audio_preparation_implementation = audio_preparation_implementation
                    text = (await self._transcribe_wav(wav_source)).strip()
                    if text:
                        await self.push_frame(
                            TranscriptionFrame(
                                text=text,
                                user_id="user",
                                timestamp=time_now_iso8601(),
                                result=None,
                            ),
                            direction,
                        )
            except Exception as exc:
                info = provider_user_error(self.provider_name, exc)
                logger.error(
                    "{} async transcription failed (error_type={}, code={})",
                    self.provider_name,
                    type(exc).__name__,
                    info.code or "unknown",
                )
                await self.push_frame(
                    ErrorFrame(error=f"{self.provider_name} async error: {info.message}"),
                    direction,
                )
            finally:
                if wav_source is not None:
                    wav_source.close()
                if artifact is not None:
                    try:
                        await artifact.release_async()
                    except Exception as exc:
                        logger.debug(
                            "{} Rust WAV lease release failed (error_type={})",
                            self.provider_name,
                            type(exc).__name__,
                        )
                self._audio_preparation_implementation = None
                self._reset_buffer()
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)


class DeepgramAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "Deepgram"

    def __init__(
        self,
        *,
        api_key: str,
        model: str | None = None,
        language: Language | str | None,
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress, diarize=diarize)
        self._api_key = api_key
        self._model = str(model or Config.DEEPGRAM_MODEL or "nova-3")
        self._language = language
        self._custom_vocab = custom_vocab

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        async with prepare_provider_wav_stream(wav_source, provider="deepgram_async", model=self._model) as (
            audio_source,
            prepared,
        ):
            self._audio_preparation_implementation = prepared.implementation

            async def _call(session: aiohttp.ClientSession) -> dict[str, Any]:
                return await _stt.transcribe_with_deepgram_pre_recorded(
                    session=session,
                    api_key=self._api_key,
                    audio_source=audio_source,
                    filename=f"audio{prepared.path.suffix}",
                    content_type=prepared.content_type,
                    model=self._model,
                    language=self._language,
                    custom_vocab=self._custom_vocab,
                    diarize=self._diarize,
                    on_progress=self._on_progress,
                )

            payload = await _call(self._session) if self._session else None
            if payload is None:
                async with aiohttp.ClientSession() as session:
                    payload = await _call(session)
            return deepgram_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)


class OpenAIAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "OpenAI"

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        language: Language | str | None,
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress, diarize=diarize)
        self._api_key = api_key
        self._model = model
        self._language = language
        self._custom_vocab = custom_vocab

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        async with prepare_provider_wav_stream(wav_source, provider="openai_async", model=self._model) as (
            audio_source,
            prepared,
        ):
            self._audio_preparation_implementation = prepared.implementation

            async def _call(session: aiohttp.ClientSession) -> dict[str, Any]:
                return await _stt.transcribe_with_openai_audio_transcription(
                    session=session,
                    api_key=self._api_key,
                    audio_source=audio_source,
                    filename=f"audio{prepared.path.suffix}",
                    content_type=prepared.content_type,
                    model=self._model,
                    language=self._language,
                    custom_vocab=self._custom_vocab,
                    diarize=self._diarize,
                    on_progress=self._on_progress,
                )

            payload = await _call(self._session) if self._session else None
            if payload is None:
                async with aiohttp.ClientSession() as session:
                    payload = await _call(session)
            return openai_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)


class OpenRouterSTTProcessor(_BufferedAsyncProcessor):
    provider_name = "openrouter_stt"

    def __init__(
        self,
        *,
        api_key: str,
        model: str = OPENROUTER_MAI_TRANSCRIBE_MODEL,
        language: Language | str | None,
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress, diarize=False)
        self._api_key = api_key
        self._model = model
        self._language = language

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        async with prepare_provider_wav_stream(wav_source, provider="openrouter_stt", model=self._model) as (
            _audio_source,
            prepared,
        ):
            self._audio_preparation_implementation = prepared.implementation

            async def _call(session: aiohttp.ClientSession) -> dict[str, Any]:
                return await transcribe_openrouter_file(
                    session=session,
                    api_key=self._api_key,
                    path=prepared.path,
                    content_type=prepared.content_type,
                    model=self._model,
                    language=self._language,
                    on_progress=self._on_progress,
                    request_word_timestamps=False,
                )

            if self._session is not None:
                payload = await _call(self._session)
            else:
                async with aiohttp.ClientSession() as session:
                    payload = await _call(session)
            return openai_transcript_payload_to_text(payload, prefer_speaker_labels=False)


class GeminiAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "Gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model: str | None = None,
        language: Language | str | None,
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress, diarize=diarize)
        self._api_key = api_key
        self._model = str(model or Config.GEMINI_STT_MODEL or Config.DEFAULT_GEMINI_STT_MODEL)
        self._language = language
        self._custom_vocab = custom_vocab

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        async with prepare_provider_wav_stream(wav_source, provider="gemini_stt", model=self._model) as (
            audio_source,
            prepared,
        ):
            self._audio_preparation_implementation = prepared.implementation

            async def _call(session: aiohttp.ClientSession) -> dict[str, Any]:
                return await _stt.transcribe_with_gemini_audio(
                    session=session,
                    api_key=self._api_key,
                    audio_source=audio_source,
                    filename=f"audio{prepared.path.suffix}",
                    content_type=prepared.content_type,
                    model=self._model,
                    language=self._language,
                    custom_vocab=self._custom_vocab,
                    diarize=self._diarize,
                    on_progress=self._on_progress,
                )

            payload = await _call(self._session) if self._session else None
            if payload is None:
                async with aiohttp.ClientSession() as session:
                    payload = await _call(session)
            return gemini_transcript_payload_to_text(payload)


class GladiaAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "Gladia"

    def __init__(
        self,
        *,
        api_key: str,
        language: Language | str | None,
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress, diarize=diarize)
        self._api_key = api_key
        self._language = language
        self._custom_vocab = custom_vocab

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        async with prepare_provider_wav_stream(wav_source, provider="gladia_async", model="default") as (
            audio_source,
            prepared,
        ):
            self._audio_preparation_implementation = prepared.implementation

            async def _call(session: aiohttp.ClientSession) -> dict[str, Any]:
                return await _stt.transcribe_with_gladia_pre_recorded(
                    session=session,
                    api_key=self._api_key,
                    audio_source=audio_source,
                    filename=f"audio{prepared.path.suffix}",
                    content_type=prepared.content_type,
                    language=self._language,
                    custom_vocab=self._custom_vocab,
                    diarize=self._diarize,
                    on_progress=self._on_progress,
                )

            payload = await _call(self._session) if self._session else None
            if payload is None:
                async with aiohttp.ClientSession() as session:
                    payload = await _call(session)
            return gladia_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)


class SpeechmaticsAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "Speechmatics"

    def __init__(
        self,
        *,
        api_key: str,
        language: Language | str | None,
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
        base_url: str | None = None,
        raw_transport: Callable[..., Any] | None = None,
        on_response_complete: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress, diarize=diarize)
        self._api_key = api_key
        self._language = language
        self._custom_vocab = custom_vocab
        self._base_url = base_url
        self._raw_transport = raw_transport
        self._on_response_complete = on_response_complete

    async def _transcribe_wav(self, wav_source: BinaryIO) -> str:
        async def _call(
            session: aiohttp.ClientSession, audio_source: BinaryIO, filename: str, content_type: str
        ) -> dict[str, Any]:
            return await _stt.transcribe_with_speechmatics_batch(
                session=session,
                api_key=self._api_key,
                audio_source=audio_source,
                filename=filename,
                content_type=content_type,
                language=self._language,
                custom_vocab=self._custom_vocab,
                diarize=self._diarize,
                on_progress=self._on_progress,
                base_url=self._base_url,
                raw_transport=self._raw_transport,
                on_response_complete=self._on_response_complete,
                audio_preparation_implementation=(self._audio_preparation_implementation),
            )

        async def _transcribe(audio_source: BinaryIO, filename: str, content_type: str) -> str:
            if self._session is not None:
                payload = await _call(self._session, audio_source, filename, content_type)
            else:
                async with aiohttp.ClientSession() as session:
                    payload = await _call(session, audio_source, filename, content_type)
            return speechmatics_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)

        endpoint = self._base_url or os.getenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL")
        if self._raw_transport is not None or speechmatics_batch_endpoint_is_custom(endpoint):
            # An injected replay/custom endpoint owns its existing exact WAV
            # contract; it cannot inherit public SaaS format capabilities.
            return await _transcribe(wav_source, "audio.wav", "audio/wav")
        async with prepare_provider_wav_stream(wav_source, provider="speechmatics_async", model="enhanced") as (
            audio_source,
            prepared,
        ):
            self._audio_preparation_implementation = prepared.implementation
            return await _transcribe(audio_source, f"audio{prepared.path.suffix}", prepared.content_type)
