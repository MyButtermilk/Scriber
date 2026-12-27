"""Pipecat FrameProcessor adapters for buffered async/batch cloud STT providers."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import IO, Any

import aiohttp
from loguru import logger
from pipecat.frames.frames import Frame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.transcriptions.language import Language

from src import cloud_async_stt as _stt
from src.audio_prepare import prepare_provider_wav_stream
from src.buffered_stt import BufferedWavProcessor
from src.cloud_async_stt import (
    OPENROUTER_MAI_TRANSCRIBE_MODEL,
    deepgram_transcript_payload_to_text,
    gemini_transcript_payload_to_text,
    openai_transcript_payload_to_text,
    speechmatics_transcript_payload_to_text,
    transcribe_openrouter_file,
)
from src.config import Config
from src.core.provider_audio_formats import speechmatics_batch_endpoint_is_custom
from src.core.speechmatics_language import speechmatics_language
from src.gladia_stt import gladia_transcript_payload_to_text


class _BufferedAsyncProcessor(BufferedWavProcessor):
    """Cloud adapters can use the single Tauri capture lease in place of the spool."""

    provider_name = "cloud"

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
        super().__init__(session=session, on_progress=on_progress)
        self._diarize = bool(diarize)
        self._api_key = api_key
        self._language = language
        self._custom_vocab = custom_vocab
        self._capture_wav_artifact = None
        self._capture_wav_adoption_open = True
        self._audio_preparation_implementation: str | None = None

    def __del__(self) -> None:
        super().__del__()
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

    async def _open_wav(self) -> IO[bytes]:
        artifact = self._capture_wav_artifact
        if artifact is not None and artifact.matches_pcm(
            sample_rate=self._sample_rate, channels=self._channels, pcm_bytes=self._buffer_size
        ):
            try:
                wav = await artifact.open_async()
                if wav is not None:
                    self._audio_preparation_implementation = "wav_pcm16_file_v1"
                    return wav
            except (OSError, RuntimeError) as exc:
                logger.warning(
                    "{} Rust WAV artifact rejected; using PCM spool fallback ({})",
                    self.provider_name,
                    type(exc).__name__,
                )
        self._audio_preparation_implementation = "python_reserved_wav_header_v1"
        return await super()._open_wav()

    async def _finish(self, frame: Frame, direction: FrameDirection) -> None:
        self._capture_wav_adoption_open = False
        try:
            await super()._finish(frame, direction)
        finally:
            artifact, self._capture_wav_artifact = self._capture_wav_artifact, None
            self._audio_preparation_implementation = None
            if artifact is not None:
                try:
                    await artifact.release_async()
                except Exception as exc:
                    logger.debug("{} Rust WAV lease release failed ({})", self.provider_name, type(exc).__name__)

    async def _submit_prepared(
        self,
        wav_source: IO[bytes],
        provider: str,
        transcribe: Callable[..., Awaitable[dict[str, Any]]],
        *,
        model: str | None = None,
        deletes_remote_copy: bool = False,
    ) -> dict[str, Any]:
        # Gladia uses the default preparation profile and takes no model argument.
        async with (
            prepare_provider_wav_stream(
                wav_source, provider=provider, model=model or "default", captured_mp3=self._captured_mp3
            ) as (
                audio_source,
                prepared,
            ),
            self._client() as session,
        ):
            self._audio_preparation_implementation = prepared.implementation
            return await transcribe(
                session=session,
                api_key=self._api_key,
                audio_source=audio_source,
                filename=f"audio{prepared.path.suffix}",
                content_type=prepared.content_type,
                language=self._language,
                custom_vocab=self._custom_vocab,
                diarize=self._diarize,
                on_progress=self._on_progress,
                **({"model": model} if model is not None else {}),
                **({"cleanup_tasks": self._cleanup_tasks} if deletes_remote_copy else {}),
            )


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
        super().__init__(
            api_key=api_key,
            language=language,
            custom_vocab=custom_vocab,
            session=session,
            on_progress=on_progress,
            diarize=diarize,
        )
        self._model = str(model or Config.DEEPGRAM_MODEL or "nova-3")

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        payload = await self._submit_prepared(
            wav_source, "deepgram_async", _stt.transcribe_with_deepgram_pre_recorded, model=self._model
        )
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
        super().__init__(
            api_key=api_key,
            language=language,
            custom_vocab=custom_vocab,
            session=session,
            on_progress=on_progress,
            diarize=diarize,
        )
        self._model = model

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        payload = await self._submit_prepared(
            wav_source, "openai_async", _stt.transcribe_with_openai_audio_transcription, model=self._model
        )
        return openai_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)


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
        super().__init__(
            api_key=api_key,
            language=language,
            custom_vocab=custom_vocab,
            session=session,
            on_progress=on_progress,
            diarize=diarize,
        )
        self._model = str(model or Config.GEMINI_STT_MODEL or Config.DEFAULT_GEMINI_STT_MODEL)

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        payload = await self._submit_prepared(
            wav_source,
            "gemini_stt",
            _stt.transcribe_with_gemini_audio,
            model=self._model,
            deletes_remote_copy=True,
        )
        return gemini_transcript_payload_to_text(payload)


class GladiaAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "Gladia"

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        payload = await self._submit_prepared(
            wav_source, "gladia_async", _stt.transcribe_with_gladia_pre_recorded, deletes_remote_copy=True
        )
        return gladia_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)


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
        super().__init__(api_key=api_key, language=language, session=session, on_progress=on_progress)
        self._model = model

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        async with (
            prepare_provider_wav_stream(
                wav_source, provider="openrouter_stt", model=self._model, captured_mp3=self._captured_mp3
            ) as (_, prepared),
            self._client() as session,
        ):
            self._audio_preparation_implementation = prepared.implementation
            payload = await transcribe_openrouter_file(
                session=session,
                api_key=self._api_key,
                path=prepared.path,
                content_type=prepared.content_type,
                model=self._model,
                language=self._language,
                on_progress=self._on_progress,
                request_word_timestamps=False,
                prepared_audio=prepared,
            )
        return openai_transcript_payload_to_text(payload, prefer_speaker_labels=False)


class SpeechmaticsAsyncProcessor(_BufferedAsyncProcessor):
    provider_name = "Speechmatics"

    def __init__(
        self,
        *,
        api_key: str,
        language: Language | str | None,
        language_is_frozen: bool = False,
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
        base_url: str | None = None,
        raw_transport: Callable[..., Any] | None = None,
        on_response_complete: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            api_key=api_key,
            language=speechmatics_language(language, frozen=language_is_frozen),
            custom_vocab=custom_vocab,
            session=session,
            on_progress=on_progress,
            diarize=diarize,
        )
        self._base_url = base_url
        self._raw_transport = raw_transport
        self._on_response_complete = on_response_complete

    async def _transcribe(self, audio_source: IO[bytes], filename: str, content_type: str) -> str:
        async with self._client() as session:
            payload = await _stt.transcribe_with_speechmatics_batch(
                session=session,
                api_key=self._api_key,
                audio_source=audio_source,
                filename=filename,
                content_type=content_type,
                language=self._language,
                language_is_frozen=True,
                custom_vocab=self._custom_vocab,
                diarize=self._diarize,
                on_progress=self._on_progress,
                base_url=self._base_url,
                raw_transport=self._raw_transport,
                on_response_complete=self._on_response_complete,
                audio_preparation_implementation=self._audio_preparation_implementation,
                cleanup_tasks=self._cleanup_tasks,
            )
        return speechmatics_transcript_payload_to_text(payload, prefer_speaker_labels=self._diarize)

    def _uploads_prepared_audio(self) -> bool:
        # An injected replay/custom endpoint owns its existing exact WAV
        # contract; it cannot inherit public SaaS format capabilities.
        endpoint = self._base_url or os.getenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL")
        return self._raw_transport is None and not speechmatics_batch_endpoint_is_custom(endpoint)

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        if not self._uploads_prepared_audio():
            return await self._transcribe(wav_source, "audio.wav", "audio/wav")
        async with prepare_provider_wav_stream(
            wav_source, provider="speechmatics_async", model="enhanced", captured_mp3=self._captured_mp3
        ) as (audio_source, prepared):
            self._audio_preparation_implementation = prepared.implementation
            return await self._transcribe(audio_source, f"audio{prepared.path.suffix}", prepared.content_type)
