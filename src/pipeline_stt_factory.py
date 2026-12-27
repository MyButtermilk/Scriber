"""STT service construction and runtime configuration mixin for ScriberPipeline."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from typing import Any

import aiohttp
from loguru import logger
from pipecat.frames.frames import EndFrame
from pipecat.services.stt_service import STTService
from pipecat.transcriptions.language import Language

from src import cohere_model as cohere
from src.config import Config
from src.core.provider_audio_formats import (
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    SPEECHMATICS_REALTIME_DEFAULT_BASE_URL,
    AudioInputFormat,
    ProviderAudioCapabilityError,
    ProviderAudioRouteKind,
    batch_route_for_provider,
    realtime_route_for_provider,
    require_exact_audio_input_format,
    resolve_provider_audio_capabilities,
    speechmatics_realtime_base_url,
)
from src.core.provider_errors import SpeechmaticsLanguageRequired
from src.pipeline_analyzers import _redact_provider_error_text
from src.pipeline_processors import (
    _filter_supported_kwargs,
    _mistral_segmented_live_model,
    _provider_commit_results,
)
from src.runtime.env_values import env_float
from src.runtime.remote_cleanup import close_transport_in_background
from src.runtime.task_supervisor import AsyncTaskSupervisor
from src.soniox_region import soniox_realtime_websocket_url, soniox_rest_api_base_url

_GROQ_OPENAI_V1_BASE_URL = "https://api.groq.com/openai/v1"


def _pl() -> Any:
    return sys.modules["src.pipeline"]


class _ScriberPipelineSttFactoryMixin:
    """Builds Pipecat/async STT service instances for all supported transcription providers."""

    # Retain only the ID for stop budgets and diagnostics, never the large session.
    onnx_model_name: str | None = None

    def stt_runtime_configuration(self) -> dict[str, Any]:
        """Return the effective, credential-free STT route for diagnostics."""

        service = str(self.service_name or "").strip().lower()
        frozen_provider_route = str((self.execution_route or {}).get("provider_route") or "").strip()
        soniox_async = service == "soniox_async" or (
            service == "soniox"
            and self.soniox_replay_url is None
            and (
                frozen_provider_route == "async_transcription"
                if self.execution_route is not None
                else Config.SONIOX_MODE == "async"
            )
        )
        configured_models = Config.transcription_provider_models()

        models: dict[str, str] = {
            "soniox": (
                configured_models["soniox-async"]
                if soniox_async
                else self.soniox_replay_model or configured_models["soniox-realtime"]
            ),
            "soniox_async": configured_models["soniox-async"],
            "mistral": configured_models["mistral-realtime"],
            "mistral_async": configured_models["mistral-async"],
            "smallest": configured_models["smallest-realtime"],
            "smallest_async": configured_models["smallest-async"],
            "assemblyai": configured_models["assemblyai"],
            "assemblyai_realtime": configured_models["assemblyai-realtime"],
            "google": configured_models["google"],
            "gemini_stt": configured_models["gemini-stt"],
            "gemini_realtime": configured_models["gemini-realtime"],
            "elevenlabs": configured_models["elevenlabs"],
            "deepgram": configured_models["deepgram"],
            "deepgram_async": configured_models["deepgram-async"],
            "openai": configured_models["openai"],
            "openai_async": configured_models["openai-async"],
            "openrouter_stt": configured_models["openrouter_stt"],
            "azure_mai": configured_models["azure_mai"],
            "gladia": configured_models["gladia"],
            "gladia_async": configured_models["gladia-async"],
            "groq": configured_models["groq"],
            "speechmatics": configured_models["speechmatics"],
            "speechmatics_async": configured_models["speechmatics-async"],
            "modulate": configured_models["modulate-realtime"],
            "modulate_async": configured_models["modulate-async"],
            "meta_stt": configured_models["meta-realtime"],
            "meta_stt_async": configured_models["meta-async"],
            "onnx_local": self.onnx_model_name or configured_models["onnx_local"],
        }
        modes: dict[str, str] = {
            "soniox": "batch" if soniox_async else "realtime",
            "soniox_async": "batch",
            "mistral": "segmented",
            "mistral_async": "batch",
            "smallest": "realtime",
            "smallest_async": "batch",
            "assemblyai": "batch",
            "assemblyai_realtime": "realtime",
            "google": "realtime",
            "gemini_stt": "batch",
            "gemini_realtime": "realtime",
            "elevenlabs": "realtime",
            "deepgram": "realtime",
            "deepgram_async": "batch",
            "openai": "realtime",
            "openai_async": "batch",
            "openrouter_stt": "batch",
            "azure_mai": "segmented",
            "gladia": "realtime",
            "gladia_async": "batch",
            "groq": "segmented",
            "speechmatics": "realtime",
            "speechmatics_async": "batch",
            "modulate": "realtime",
            "modulate_async": "batch",
            "meta_stt": "realtime",
            "meta_stt_async": "batch",
            "onnx_local": "local",
        }
        fallback_model = models.get(service, "provider-default")
        configuration: dict[str, Any] = {
            "provider": service or "unknown",
            "model": self._execution_model(fallback_model),
            "mode": modes.get(service, "unknown"),
            "language": self._execution_language().strip() or "auto",
            "sampleRateHz": (48_000 if self._provider_replay_capture_enabled else int(Config.SAMPLE_RATE)),
            "channels": int(Config.CHANNELS),
        }
        if service in {"soniox", "soniox_async"}:
            configuration["region"] = self._execution_provider_region(Config.SONIOX_REGION)
        return configuration

    def _log_stt_runtime_configuration(self, *, workload: str) -> None:
        configuration = self.stt_runtime_configuration()
        logger.bind(
            component="pipeline",
            event="stt.runtime.configured",
            workflow=workload,
            provider=configuration["provider"],
            meta=configuration,
        ).info(
            "STT configured · provider={} · model={} · mode={} · language={}",
            configuration["provider"],
            configuration["model"],
            configuration["mode"],
            configuration["language"],
        )

    def _create_stt_service(self, session: aiohttp.ClientSession, *, for_file: bool = False):
        """Create the appropriate STT service based on configuration.

        STT services are imported lazily here to reduce app startup time.
        This saves ~500-800ms by not loading all service dependencies at launch.
        """

        def _get_api_key(service):
            return Config.get_api_key(service)

        if self.service_name in ("soniox", "soniox_async"):
            soniox_api_key = _get_api_key("soniox")
            if not soniox_api_key and self.soniox_replay_url is None:
                raise ValueError("Soniox API Key is missing.")
            use_async = (
                False
                if self.soniox_replay_url is not None
                else self.service_name == "soniox_async" or Config.SONIOX_MODE == "async"
            )
            soniox_region = self._execution_provider_region(Config.SONIOX_REGION)
            soniox_base_url = self._bind_execution_provider_endpoint(soniox_rest_api_base_url(soniox_region))
            if use_async:
                logger.info("Using Soniox async transcription mode")
                return _pl().SonioxAsyncProcessor(
                    api_key=_get_api_key("soniox"),
                    custom_vocab=self._execution_custom_vocab(),
                    model=self._execution_model(Config.SONIOX_ASYNC_MODEL),
                    session=session,
                    on_progress=self.on_progress,
                    enable_speaker_diarization=self.enable_speaker_diarization,
                    base_url=soniox_base_url,
                )
            soniox_service_cls, soniox_context_cls = _pl()._load_soniox_realtime_classes()
            if not soniox_service_cls:
                raise RuntimeError("SonioxSTTService not available.")
            settings_cls = getattr(soniox_service_cls, "Settings", None)
            if settings_cls is None:
                raise RuntimeError("Soniox realtime transcription requires Pipecat 1.14.0.")
            lang_hint = Language.EN if self.soniox_replay_url is not None else self._execution_pipecat_language()
            rt_model = self.soniox_replay_model or self._execution_model(Config.SONIOX_RT_MODEL)
            settings_candidates: dict[str, Any] = {
                "model": rt_model,
                "language_hints": [lang_hint] if lang_hint else None,
                "enable_speaker_diarization": self.enable_speaker_diarization if for_file else False,
            }
            soniox_custom_vocab = "" if self.soniox_replay_url is not None else self._execution_custom_vocab()
            if soniox_custom_vocab and soniox_context_cls:
                terms = [t.strip() for t in soniox_custom_vocab.split(",") if t.strip()]
                if terms:
                    logger.info(f"Applying custom vocabulary: {terms}")
                    settings_candidates["context"] = soniox_context_cls(terms=terms)
            settings = settings_cls(**_filter_supported_kwargs(settings_cls, settings_candidates))
            logger.info("Creating SonioxSTTService with Pipecat settings and Soniox semantic endpoint detection")
            service_kwargs: dict[str, Any] = {
                "api_key": ("local-replay" if self.soniox_replay_url is not None else soniox_api_key),
                "sample_rate": (48_000 if self._provider_replay_capture_enabled else Config.SAMPLE_RATE),
                "settings": settings,
                # Soniox v5 performs semantic endpoint detection itself. Local
                # VAD may still support UI diagnostics, but must not force a
                # transcript commit on every short pause.
                "vad_force_turn_endpoint": False,
            }
            if self.soniox_replay_url is not None:
                service_kwargs["url"] = self.soniox_replay_url
            else:
                service_kwargs["url"] = soniox_realtime_websocket_url(soniox_region)
            service = soniox_service_cls(**service_kwargs)
            if self.soniox_replay_url is not None:
                from src.runtime.provider_replay import (
                    install_soniox_replay_receive_observer,
                )

                install_soniox_replay_receive_observer(
                    service,
                    final_message_sha256=(self.soniox_replay_final_message_sha256 or ""),
                    on_last_final_token_received=(self.on_soniox_last_final_token_received),
                )
            return service

        elif self.service_name in ("mistral", "mistral_async"):
            from src.mistral_stt import (
                MistralAsyncProcessor,
                MistralRealtimeSTTService,
            )

            if not _get_api_key("mistral"):
                raise ValueError("Mistral API Key is missing.")

            if self.service_name == "mistral_async":
                logger.info("Using Mistral async transcription mode")
                return MistralAsyncProcessor(
                    api_key=_get_api_key("mistral"),
                    model=self._execution_model(Config.MISTRAL_ASYNC_MODEL),
                    language=self._execution_pipecat_language(),
                    custom_vocab=self._execution_custom_vocab(),
                    session=session,
                    on_progress=self.on_progress,
                    diarize=self.enable_speaker_diarization,
                )

            logger.info("Using Mistral realtime transcription mode")
            return MistralRealtimeSTTService(
                api_key=_get_api_key("mistral"),
                model=self._execution_model(_mistral_segmented_live_model()),
                language=self._execution_pipecat_language(),
                custom_vocab=self._execution_custom_vocab(),
                aiohttp_session=session,
            )

        elif self.service_name in ("smallest", "smallest_async"):
            from src.smallest_stt import (
                SmallestAsyncProcessor,
                SmallestRealtimeSTTService,
            )

            if not _get_api_key("smallest"):
                raise ValueError("Smallest AI API Key is missing.")

            if self.service_name == "smallest_async":
                logger.info("Using Smallest AI Pulse async transcription mode")
                return SmallestAsyncProcessor(
                    api_key=_get_api_key("smallest"),
                    language=self._execution_language(),
                    session=session,
                    on_progress=self.on_progress,
                    diarize=self.enable_speaker_diarization,
                )

            logger.info("Using Smallest AI Pulse realtime transcription mode")
            return SmallestRealtimeSTTService(
                api_key=_get_api_key("smallest"),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                aiohttp_session=session,
                sample_rate=Config.SAMPLE_RATE,
            )

        elif self.service_name == "assemblyai":
            from src.assemblyai_async_stt import (
                AssemblyAIUniversal3ProAsyncProcessor,
            )

            if not _get_api_key("assemblyai"):
                raise ValueError("AssemblyAI API Key is missing.")
            logger.info("Using AssemblyAI Universal-3.5-Pro async transcription mode")
            return AssemblyAIUniversal3ProAsyncProcessor(
                api_key=_get_api_key("assemblyai"),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                speaker_labels=self.enable_speaker_diarization,
                model=self._execution_model(Config.ASSEMBLYAI_ASYNC_MODEL),
            )

        elif self.service_name == "assemblyai_realtime":
            if not _get_api_key("assemblyai"):
                raise ValueError("AssemblyAI API Key is missing.")
            logger.info("Using AssemblyAI realtime transcription mode")
            bound_model = self._require_realtime_pcm_request_contract(
                provider="assemblyai_realtime",
                default_model=Config.ASSEMBLYAI_RT_MODEL,
            )
            return _pl()._create_assemblyai_realtime_service(
                api_key=_get_api_key("assemblyai"),
                model=bound_model,
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
            )

        elif self.service_name == "google":
            # Lazy import - only loaded when Google is used
            module = _pl().import_provider_runtime_module("google", "pipecat.services.google.stt")
            GoogleSTTService = module.GoogleSTTService
            speech_v2_module = getattr(module, "speech_v2", None)
            if getattr(speech_v2_module, "__name__", "") != "google.cloud.speech_v2":
                raise RuntimeError("Google Cloud transcription requires the verified Speech V2 API.")
            credentials_path = str(Config.GOOGLE_APPLICATION_CREDENTIALS or "").strip()
            if not credentials_path:
                raise ValueError("Google Cloud credentials path is missing.")
            settings_cls = getattr(GoogleSTTService, "Settings", None)
            if settings_cls is None:
                raise RuntimeError("Google Cloud streaming transcription requires Pipecat 1.14.0.")
            provider_route = realtime_route_for_provider("google")
            if not provider_route:
                raise ProviderAudioCapabilityError("Google Cloud has no active exact streaming route.")
            bound_model = self._require_exact_provider_request_contract(
                provider="google",
                default_route=provider_route,
                default_model="latest_long",
                route_kind=ProviderAudioRouteKind.REALTIME,
                audio_input_format=AudioInputFormat.RAW_PCM16,
                transport="decoded_pcm",
                preparation_implementation="pipecat_google_speech_v2_raw_pcm16",
            )
            selected_language = self._execution_pipecat_language()
            settings_values = {
                "model": bound_model,
                "enable_automatic_punctuation": True,
                "enable_interim_results": True,
                "enable_voice_activity_events": False,
            }
            if selected_language:
                settings_values["languages"] = [selected_language]
            settings_kwargs = _filter_supported_kwargs(settings_cls, settings_values)
            if settings_kwargs.get("model") != bound_model:
                raise RuntimeError("Google Cloud Pipecat settings cannot bind the frozen model.")
            if selected_language and settings_kwargs.get("languages") != [selected_language]:
                raise RuntimeError("Google Cloud Pipecat settings cannot bind the frozen language.")
            settings = settings_cls(**settings_kwargs)
            request_type = getattr(getattr(module, "cloud_speech", None), "StreamingRecognizeRequest", None)
            if request_type is None:
                raise RuntimeError("Google Cloud streaming transcription requires Pipecat 1.14.0.")
            return _pl()._google_finalizing_service_class(GoogleSTTService, request_type)(
                credentials_path=credentials_path,
                sample_rate=Config.SAMPLE_RATE,
                settings=settings,
            )

        elif self.service_name == "gemini_stt":
            from src.cloud_async_stt import GeminiAsyncProcessor

            api_key = Config.get_api_key("gemini_stt")
            if not api_key:
                raise ValueError("Gemini API key is missing.")
            logger.info("Using Gemini API audio transcription mode")
            return GeminiAsyncProcessor(
                api_key=api_key,
                model=self._execution_model(Config.GEMINI_STT_MODEL),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                diarize=self.enable_speaker_diarization,
            )

        elif self.service_name == "gemini_realtime":
            from src.gemini_realtime_stt import GeminiTranscribeLiveSTTService

            api_key = Config.get_api_key("gemini_realtime")
            if not api_key:
                raise ValueError("Gemini API key is missing.")
            bound_model = self._require_realtime_pcm_request_contract(
                provider="gemini_realtime",
                default_model=Config.GEMINI_REALTIME_STT_MODEL,
            )
            logger.info("Using Gemini 3.5 Transcribe Live mode")
            return GeminiTranscribeLiveSTTService(
                api_key=api_key,
                model=bound_model,
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                aiohttp_session=session,
            )

        elif self.service_name == "elevenlabs":
            from src.assemblyai_async_stt import build_keyterms_from_vocab

            # Lazy import - only loaded when ElevenLabs is used
            module = _pl().import_provider_runtime_module("elevenlabs", "pipecat.services.elevenlabs.stt")
            if not _get_api_key("elevenlabs"):
                raise ValueError("ElevenLabs API Key is missing.")

            realtime_cls = getattr(module, "ElevenLabsRealtimeSTTService", None)
            if realtime_cls is None:
                raise RuntimeError("ElevenLabs Live requires Pipecat 1.14.0.")
            commit_strategy = getattr(getattr(module, "CommitStrategy", object), "MANUAL", None)
            settings_cls = getattr(realtime_cls, "Settings", None)
            if settings_cls is None or commit_strategy is None:
                raise RuntimeError("ElevenLabs Live requires Pipecat 1.14.0 settings support.")
            bound_model = self._require_realtime_pcm_request_contract(
                provider="elevenlabs",
                default_model=Config.DEFAULT_ELEVENLABS_RT_MODEL,
            )
            language = self._execution_pipecat_language()
            elevenlabs_keyterms = build_keyterms_from_vocab(self._execution_custom_vocab())[:100]
            settings_values = {
                "model": bound_model,
                "language": language,
                "keyterms": elevenlabs_keyterms or None,
            }
            settings_kwargs = _filter_supported_kwargs(
                settings_cls,
                settings_values,
            )
            if settings_kwargs.get("model") != bound_model:
                raise RuntimeError("ElevenLabs Pipecat settings cannot bind the frozen model.")
            if elevenlabs_keyterms and (settings_kwargs.get("keyterms") != elevenlabs_keyterms):
                raise RuntimeError("ElevenLabs Pipecat settings cannot bind the frozen vocabulary.")
            settings = settings_cls(**settings_kwargs)

            logger.info(
                "ElevenLabs realtime STT: Using language={}",
                self._execution_selected_language() or "auto-detect",
            )

            class ScriberElevenLabsRealtimeSTTService(realtime_cls):
                # The server answers every commit with one committed_transcript.
                reports_provider_commit_results = True
                _cleanup_tasks: AsyncTaskSupervisor | None = None

                def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None = None) -> None:
                    self._cleanup_tasks = cleanup_tasks

                async def _on_committed_transcript(self, data):
                    try:
                        await super()._on_committed_transcript(data)
                    finally:
                        _provider_commit_results(self).settle()

                async def _disconnect_websocket(self):
                    websocket, self._websocket = self._websocket, None
                    try:
                        if websocket is not None:
                            await close_transport_in_background(
                                websocket.close,
                                self._cleanup_tasks,
                                name="elevenlabs_realtime_ws_close",
                            )
                    finally:
                        await self._call_event_handler("on_disconnected")

            return ScriberElevenLabsRealtimeSTTService(
                **_filter_supported_kwargs(
                    realtime_cls,
                    {
                        "api_key": _get_api_key("elevenlabs"),
                        "sample_rate": Config.SAMPLE_RATE,
                        "commit_strategy": commit_strategy,
                        "settings": settings,
                    },
                )
            )

        elif self.service_name == "deepgram":
            from src.assemblyai_async_stt import build_keyterms_from_vocab

            # Lazy import - only loaded when Deepgram is used
            module = _pl().import_provider_runtime_module("deepgram", "pipecat.services.deepgram.stt")
            DeepgramSTTService = module.DeepgramSTTService
            if not _get_api_key("deepgram"):
                raise ValueError("Deepgram API Key is missing.")
            settings_cls = getattr(DeepgramSTTService, "Settings", None)
            if settings_cls is None:
                raise RuntimeError("Deepgram streaming transcription requires Pipecat 1.14.0.")
            bound_model = self._require_realtime_pcm_request_contract(
                provider="deepgram",
                default_model=Config.DEEPGRAM_MODEL,
            )
            deepgram_keyterms = build_keyterms_from_vocab(self._execution_custom_vocab())
            deepgram_settings_values = {
                "model": bound_model,
                # Deepgram transcribes everything as English without a language.
                # Streaming has no detection, but nova-3 has a multilingual mode.
                "language": self._execution_pipecat_language()
                or ("multi" if bound_model.startswith("nova-3") else None),
                "interim_results": True,
                "smart_format": True,
                "punctuate": True,
                "diarize": self.enable_speaker_diarization if for_file else False,
            }
            if deepgram_keyterms:
                deepgram_settings_values["keyterm"] = deepgram_keyterms
            deepgram_settings_kwargs = _filter_supported_kwargs(
                settings_cls,
                deepgram_settings_values,
            )
            if deepgram_settings_kwargs.get("model") != bound_model:
                raise RuntimeError("Deepgram Pipecat settings cannot bind the frozen model.")
            if deepgram_keyterms and (deepgram_settings_kwargs.get("keyterm") != deepgram_keyterms):
                raise RuntimeError("Deepgram Pipecat settings cannot bind the frozen vocabulary.")
            deepgram_settings = settings_cls(**deepgram_settings_kwargs)

            pipeline_ref = self

            close_stream_cls = getattr(module, "ListenV1CloseStream", None)

            class ScriberDeepgramSTTService(DeepgramSTTService):
                reports_provider_commit_results = True
                _cleanup_tasks: AsyncTaskSupervisor | None = None
                _scriber_disconnecting: bool = False

                def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None = None) -> None:
                    self._cleanup_tasks = cleanup_tasks

                async def _connect(self):
                    self._scriber_disconnecting = False
                    await super()._connect()

                async def push_error(self, error_msg: str, exception=None, fatal: bool = False, **kwargs):
                    safe_error = _redact_provider_error_text(error_msg)
                    pipeline_ref._record_terminal_error(f"Deepgram streaming error: {safe_error}")
                    # Pipecat 1.14 also passes the error category and permanence.
                    await super().push_error(
                        error_msg=error_msg,
                        exception=exception,
                        fatal=fatal,
                        **kwargs,
                    )

                async def _on_message(self, message):
                    if self._scriber_disconnecting:
                        return
                    await super()._on_message(message)
                    # Deepgram answers each Finalize with one from_finalize result.
                    if getattr(message, "is_final", False) and getattr(message, "from_finalize", False):
                        _provider_commit_results(self).settle()

                async def _disconnect(self):
                    if not self._connection_task:
                        return
                    self._scriber_disconnecting = True
                    if self._cleanup_tasks is None:
                        await super()._disconnect()
                        return
                    connection, self._connection = self._connection, None
                    connection_task, self._connection_task = self._connection_task, None

                    async def _finish_disconnect() -> None:
                        try:
                            if connection is not None and close_stream_cls is not None:
                                with contextlib.suppress(Exception):
                                    await connection.send_close_stream(close_stream_cls(type="CloseStream"))
                        finally:
                            connection_task.cancel()
                            with contextlib.suppress(BaseException):
                                await connection_task

                    await close_transport_in_background(
                        _finish_disconnect,
                        self._cleanup_tasks,
                        name="deepgram_realtime_ws_close",
                    )

            return ScriberDeepgramSTTService(
                api_key=_get_api_key("deepgram"),
                encoding="linear16",
                channels=Config.CHANNELS,
                sample_rate=Config.SAMPLE_RATE,
                settings=deepgram_settings,
            )

        elif self.service_name == "deepgram_async":
            from src.cloud_async_stt import DeepgramAsyncProcessor

            if not _get_api_key("deepgram"):
                raise ValueError("Deepgram API Key is missing.")
            logger.info("Using Deepgram async pre-recorded transcription mode")
            return DeepgramAsyncProcessor(
                api_key=_get_api_key("deepgram"),
                model=self._execution_model(Config.DEEPGRAM_MODEL),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                diarize=self.enable_speaker_diarization,
            )

        elif self.service_name == "openai":
            # Lazy import - only loaded when OpenAI is used
            module = _pl().import_provider_runtime_module("openai", "pipecat.services.openai.stt")
            OpenAIRealtimeSTTService = getattr(module, "OpenAIRealtimeSTTService", None)
            if not _get_api_key("openai"):
                raise ValueError("OpenAI API Key is missing.")
            if OpenAIRealtimeSTTService is None:
                raise RuntimeError("OpenAI Realtime STT requires Pipecat 1.14.0.")
            settings_cls = getattr(OpenAIRealtimeSTTService, "Settings", None)
            if settings_cls is None:
                raise RuntimeError("OpenAI Realtime STT requires Pipecat 1.14.0 settings support.")
            bound_model = self._require_realtime_pcm_request_contract(
                provider="openai",
                default_model=Config.OPENAI_REALTIME_STT_MODEL,
            )
            settings = settings_cls(
                model=bound_model,
                language=self._execution_pipecat_language(),
            )

            class ScriberOpenAIRealtimeSTTService(OpenAIRealtimeSTTService):
                # Every commit ends in exactly one completed or failed event.
                reports_provider_commit_results = True
                _cleanup_tasks: AsyncTaskSupervisor | None = None

                def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None = None) -> None:
                    self._cleanup_tasks = cleanup_tasks

                async def _handle_transcription_completed(self, evt):
                    try:
                        await super()._handle_transcription_completed(evt)
                    finally:
                        _provider_commit_results(self).settle()

                async def _handle_transcription_failed(self, evt):
                    try:
                        await super()._handle_transcription_failed(evt)
                    finally:
                        _provider_commit_results(self).settle()

                async def _disconnect_websocket(self):
                    self._session_ready = False
                    websocket, self._websocket = self._websocket, None
                    try:
                        if websocket is not None:
                            await close_transport_in_background(
                                websocket.close,
                                self._cleanup_tasks,
                                name="openai_realtime_ws_close",
                            )
                    finally:
                        await self._call_event_handler("on_disconnected")

            return ScriberOpenAIRealtimeSTTService(
                api_key=_get_api_key("openai"),
                settings=settings,
                turn_detection=False,
            )

        elif self.service_name == "openai_async":
            from src.cloud_async_stt import OpenAIAsyncProcessor

            if not _get_api_key("openai"):
                raise ValueError("OpenAI API Key is missing.")
            logger.info("Using OpenAI async audio transcription mode")
            return OpenAIAsyncProcessor(
                api_key=_get_api_key("openai"),
                model=self._execution_model(Config.OPENAI_STT_MODEL),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                diarize=self.enable_speaker_diarization,
            )

        elif self.service_name == "openrouter_stt":
            from src.cloud_async_stt import (
                OPENROUTER_MAI_TRANSCRIBE_MODELS,
                OPENROUTER_STT_URL,
                OpenRouterSTTProcessor,
            )

            api_key = _get_api_key("openrouter_stt")
            if not api_key:
                raise ValueError("OpenRouter API Key is missing.")
            bound_model = self._execution_model(Config.DEFAULT_OPENROUTER_STT_MODEL)
            if bound_model not in OPENROUTER_MAI_TRANSCRIBE_MODELS:
                raise ProviderAudioCapabilityError("OpenRouter STT has no active exact model contract.")
            provider_route = batch_route_for_provider("openrouter_stt")
            if not provider_route:
                raise ProviderAudioCapabilityError("OpenRouter STT has no active exact batch request contract.")
            capability = resolve_provider_audio_capabilities(
                "openrouter_stt",
                provider_route,
                bound_model,
            )
            require_exact_audio_input_format(
                capability,
                AudioInputFormat.MP3,
                route_kind=ProviderAudioRouteKind.BATCH,
            )
            self._bind_execution_provider_endpoint(OPENROUTER_STT_URL)
            logger.info("Using Microsoft MAI Transcribe through OpenRouter")
            return OpenRouterSTTProcessor(
                api_key=api_key,
                model=bound_model,
                language=self._execution_language(),
                session=session,
                on_progress=self.on_progress,
            )

        elif self.service_name == "azure_mai":
            from src.azure_mai_stt import (
                AzureMaiTranscribeSTTService,
                validate_azure_mai_region,
            )

            api_key = _get_api_key("azure_mai")
            if not api_key and self.azure_mai_raw_transport is None:
                raise ValueError("Azure MAI Speech Key is missing.")
            logger.info("Using Microsoft MAI Transcribe Pipecat STT service")
            bound_model = self._execution_model(Config.AZURE_MAI_MODEL)
            provider_route = batch_route_for_provider("azure_mai")
            if not provider_route:
                raise ProviderAudioCapabilityError("Azure MAI has no active exact batch request contract.")
            capability = resolve_provider_audio_capabilities(
                "azure_mai",
                provider_route,
                bound_model,
            )
            require_exact_audio_input_format(
                capability,
                AudioInputFormat.MP3,
                route_kind=ProviderAudioRouteKind.BATCH,
            )
            azure_region = validate_azure_mai_region(
                self._execution_provider_region(getattr(Config, "AZURE_MAI_REGION", None)), model=bound_model
            )
            self._bind_execution_provider_endpoint(f"azure-mai-region:{azure_region}")
            return AzureMaiTranscribeSTTService(
                speech_key=("local-replay" if self.azure_mai_raw_transport is not None else api_key),
                region=azure_region,
                language=self._execution_language(),
                model=bound_model,
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                raw_transport=self.azure_mai_raw_transport,
                on_response_complete=self.on_provider_response_complete,
                on_encoder_marker=self.on_audio_start_marker,
                capture_time_mp3_enabled=(self.azure_mai_capture_time_mp3_enabled),
            )

        elif self.service_name == "gladia":
            # Lazy import - only loaded when Gladia is used
            module = _pl().import_provider_runtime_module("gladia", "pipecat.services.gladia.stt")
            GladiaSTTService = module.GladiaSTTService
            if not _get_api_key("gladia"):
                raise ValueError("Gladia API Key is missing.")

            class ScriberGladiaSTTService(GladiaSTTService):
                _cleanup_tasks: AsyncTaskSupervisor | None = None

                def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None = None) -> None:
                    self._cleanup_tasks = cleanup_tasks

                async def _disconnect_websocket(self):
                    websocket, self._websocket = self._websocket, None
                    try:
                        if websocket is not None:
                            await close_transport_in_background(
                                websocket.close,
                                self._cleanup_tasks,
                                name="gladia_realtime_ws_close",
                            )
                    finally:
                        await self._call_event_handler("on_disconnected")

                async def stop(self, frame: EndFrame):
                    await STTService.stop(self, frame)
                    # After stop_recording Gladia finalizes the remaining audio,
                    # sends the trailing finals and closes the socket with 1000.
                    # A final from an earlier utterance proves nothing about the
                    # last one, so wait for that close; it must end the receive
                    # loop instead of reconnecting to the finished session.
                    self._disconnecting = True
                    receive_task = self._receive_task
                    try:
                        await self._send_stop_recording()
                    except Exception as exc:
                        logger.debug("Gladia stop_recording failed (error_type={})", type(exc).__name__)
                        receive_task = None

                    timeout = env_float(
                        "SCRIBER_GLADIA_STOP_FINAL_TIMEOUT_SECONDS",
                        3.0,
                        minimum=0.25,
                        maximum=10.0,
                    )
                    if receive_task is not None and not receive_task.done():
                        _done, pending = await asyncio.wait({receive_task}, timeout=timeout)
                        if pending:
                            logger.debug(f"Timed out waiting {timeout:g}s for Gladia to close the finished session")

                    await self._disconnect()

            settings_cls = getattr(GladiaSTTService, "Settings", None)
            if settings_cls is None:
                raise RuntimeError("Gladia realtime transcription requires Pipecat 1.14.0.")
            gladia_settings = settings_cls(
                **_filter_supported_kwargs(
                    settings_cls,
                    {
                        "model": "solaria-1",
                        "language": self._execution_pipecat_language(),
                        "enable_vad": False,
                    },
                )
            )

            return ScriberGladiaSTTService(
                **_filter_supported_kwargs(
                    GladiaSTTService,
                    {
                        "api_key": _get_api_key("gladia"),
                        "sample_rate": Config.SAMPLE_RATE,
                        "channels": Config.CHANNELS,
                        "settings": gladia_settings,
                    },
                )
            )

        elif self.service_name == "gladia_async":
            from src.cloud_async_stt import GladiaAsyncProcessor

            if not _get_api_key("gladia"):
                raise ValueError("Gladia API Key is missing.")
            logger.info("Using Gladia pre-recorded async transcription mode")
            return GladiaAsyncProcessor(
                api_key=_get_api_key("gladia"),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                diarize=self.enable_speaker_diarization,
            )

        elif self.service_name == "groq":
            # Lazy import - only loaded when Groq is used
            module = _pl().import_provider_runtime_module("groq", "pipecat.services.groq.stt")
            GroqSTTService = module.GroqSTTService
            if not _get_api_key("groq"):
                raise ValueError("Groq API Key is missing.")
            settings_cls = getattr(GroqSTTService, "Settings", None)
            if settings_cls is None:
                raise RuntimeError("Groq transcription requires Pipecat 1.14.0.")
            provider_route = batch_route_for_provider("groq")
            if not provider_route:
                raise ProviderAudioCapabilityError("Groq has no active exact segmented request route.")
            bound_model = self._require_exact_provider_request_contract(
                provider="groq",
                default_route=provider_route,
                default_model="whisper-large-v3-turbo",
                route_kind=ProviderAudioRouteKind.BATCH,
                audio_input_format=AudioInputFormat.WAV_PCM16,
                transport="decoded_pcm",
                preparation_implementation="pipecat_segmented_wav_pcm16",
            )
            bound_language = self._execution_pipecat_language()
            bound_prompt = (
                "Likely vocabulary: " + self._execution_custom_vocab() if self._execution_custom_vocab() else None
            )
            settings_values = {
                "model": bound_model,
                "language": bound_language,
                "prompt": bound_prompt,
            }
            settings_kwargs = _filter_supported_kwargs(settings_cls, settings_values)
            if settings_kwargs.get("model") != bound_model:
                raise RuntimeError("Groq Pipecat settings cannot bind the frozen model.")
            if bound_language and settings_kwargs.get("language") != bound_language:
                raise RuntimeError("Groq Pipecat settings cannot bind the frozen language.")
            if bound_prompt and settings_kwargs.get("prompt") != bound_prompt:
                raise RuntimeError("Groq Pipecat settings cannot bind the frozen vocabulary.")
            settings = settings_cls(**settings_kwargs)
            service_kwargs = _filter_supported_kwargs(
                GroqSTTService,
                {
                    "api_key": _get_api_key("groq"),
                    "base_url": self._bind_execution_provider_endpoint(_GROQ_OPENAI_V1_BASE_URL),
                    "settings": settings,
                },
            )
            if service_kwargs.get("base_url") != _GROQ_OPENAI_V1_BASE_URL:
                raise RuntimeError("Groq Pipecat service cannot bind the verified v1 API.")
            return GroqSTTService(**service_kwargs)

        elif self.service_name == "speechmatics":
            from src.assemblyai_async_stt import build_keyterms_from_vocab

            # Lazy import - only loaded when Speechmatics is used
            module = _pl().import_provider_runtime_module("speechmatics", "pipecat.services.speechmatics.stt")
            SpeechmaticsSTTService = module.SpeechmaticsSTTService
            if not _get_api_key("speechmatics"):
                raise ValueError("Speechmatics API Key is missing.")
            settings_cls = getattr(SpeechmaticsSTTService, "Settings", None)
            turn_detection_cls = getattr(SpeechmaticsSTTService, "TurnDetectionMode", None)
            if settings_cls is None or turn_detection_cls is None:
                raise RuntimeError("Speechmatics realtime transcription requires Pipecat 1.14.0.")
            bound_model = self._require_realtime_pcm_request_contract(
                provider="speechmatics",
                default_model="linden-1",
            )
            speechmatics_terms = build_keyterms_from_vocab(self._execution_custom_vocab())
            additional_vocab_cls = getattr(
                SpeechmaticsSTTService,
                "AdditionalVocabEntry",
                getattr(module, "AdditionalVocabEntry", None),
            )
            if speechmatics_terms and additional_vocab_cls is None:
                raise RuntimeError("Speechmatics Pipecat service cannot bind the frozen vocabulary.")
            additional_vocab = (
                [additional_vocab_cls(content=term) for term in speechmatics_terms]
                if additional_vocab_cls is not None
                else []
            )
            bound_language = self._execution_pipecat_language()
            if bound_language is None:
                raise SpeechmaticsLanguageRequired()
            diarize = bool(self.enable_speaker_diarization if for_file else False)
            settings_values = {
                "model": bound_model,
                "language": bound_language,
                "additional_vocab": additional_vocab,
                # Agent STT closes turns itself at pauses. Scriber attaches no local
                # VAD to native streams, so EXTERNAL turns would never finalize.
                "turn_detection_mode": turn_detection_cls.VAD,
                "enable_diarization": diarize,
                # Pipecat 1.14 formats every final with this template, even
                # without diarization; plain dictation must stay plain text.
                "speaker_active_format": ("[Speaker {speaker_id}]: {text}" if diarize else "{text}"),
            }
            settings_kwargs = _filter_supported_kwargs(
                settings_cls,
                settings_values,
            )
            if settings_kwargs.get("model") != bound_model:
                raise RuntimeError("Speechmatics Pipecat settings cannot bind the frozen model.")
            if settings_kwargs.get("language") != bound_language:
                raise RuntimeError("Speechmatics Pipecat settings cannot bind the frozen language.")
            if speechmatics_terms and (settings_kwargs.get("additional_vocab") != additional_vocab):
                raise RuntimeError("Speechmatics Pipecat settings cannot bind the frozen vocabulary.")
            if settings_kwargs.get("turn_detection_mode") != turn_detection_cls.VAD:
                raise RuntimeError("Speechmatics Pipecat settings cannot bind provider turn detection.")
            settings = settings_cls(**settings_kwargs)
            speechmatics_base_url = self._bind_execution_provider_endpoint(
                speechmatics_realtime_base_url(
                    os.getenv(
                        "SPEECHMATICS_RT_URL",
                        SPEECHMATICS_REALTIME_DEFAULT_BASE_URL,
                    )
                )
            )
            service_kwargs = _filter_supported_kwargs(
                SpeechmaticsSTTService,
                {
                    "api_key": _get_api_key("speechmatics"),
                    "base_url": speechmatics_base_url,
                    "sample_rate": Config.SAMPLE_RATE,
                    "settings": settings,
                },
            )
            if service_kwargs.get("base_url") != speechmatics_base_url:
                raise RuntimeError("Speechmatics Pipecat service cannot bind the frozen endpoint.")
            return _pl()._speechmatics_stop_flushing_service_class(SpeechmaticsSTTService)(**service_kwargs)

        elif self.service_name == "speechmatics_async":
            from src.cloud_async_stt import SpeechmaticsAsyncProcessor

            api_key = _get_api_key("speechmatics")
            if not api_key and self.speechmatics_batch_raw_transport is None:
                raise ValueError("Speechmatics API Key is missing.")
            logger.info("Using Speechmatics batch async transcription mode")
            speechmatics_base_url = self._bind_execution_provider_endpoint(
                SPEECHMATICS_BATCH_DEFAULT_BASE_URL
                if self.speechmatics_batch_raw_transport is not None
                else os.getenv(
                    "SCRIBER_SPEECHMATICS_BATCH_BASE_URL",
                    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
                )
            )
            return SpeechmaticsAsyncProcessor(
                api_key=("local-replay" if self.speechmatics_batch_raw_transport is not None else api_key),
                language=self._execution_language(),
                language_is_frozen=True,
                custom_vocab=self._execution_custom_vocab(),
                session=session,
                on_progress=self.on_progress,
                diarize=self.enable_speaker_diarization,
                base_url=speechmatics_base_url,
                raw_transport=self.speechmatics_batch_raw_transport,
                on_response_complete=self.on_provider_response_complete,
            )

        elif self.service_name in {"meta_stt", "meta_stt_async"}:
            from src.meta_stt import MetaAsyncProcessor, MetaRealtimeSTTService

            api_key = _get_api_key("meta_stt")
            if not api_key:
                raise ValueError("Meta API key is missing.")
            options = dict(
                api_key=api_key,
                model=self._execution_model(Config.META_STT_MODEL),
                language=self._execution_language(),
                custom_vocab=self._execution_custom_vocab(),
                session=session,
            )
            if self.service_name == "meta_stt_async" or for_file:
                return MetaAsyncProcessor(**options, on_progress=self.on_progress)
            return MetaRealtimeSTTService(**options, sample_rate=Config.SAMPLE_RATE, channels=Config.CHANNELS)

        elif self.service_name in {"modulate", "modulate_async"}:
            from src.modulate_stt import (
                ModulateAsyncProcessor,
                ModulateRealtimeSTTService,
            )

            api_key = _get_api_key("modulate")
            if not api_key:
                raise ValueError("Modulate API Key is missing.")
            if self.service_name == "modulate_async":
                logger.info("Using Modulate multilingual batch transcription mode")
                return ModulateAsyncProcessor(
                    api_key=api_key,
                    language=self._execution_language(),
                    session=session,
                    on_progress=self.on_progress,
                )
            logger.info("Using Modulate multilingual realtime transcription mode")
            return ModulateRealtimeSTTService(
                api_key=api_key,
                language=self._execution_language(),
                aiohttp_session=session,
                sample_rate=Config.SAMPLE_RATE,
                channels=Config.CHANNELS,
            )

        elif self.service_name == "onnx_local":
            from src.onnx_local_service import OnnxLocalBufferedSTTService

            model_name = self.onnx_model_name or self._execution_model(Config.ONNX_MODEL)
            self.onnx_model_name = model_name
            # A resumed job retains its frozen model even if the user switched
            # between Q4 and a different format while it was waiting.
            return OnnxLocalBufferedSTTService(
                model_name=model_name,
                language=self._execution_language() if for_file else Config.LANGUAGE,
                quantization=cohere.default_quantization(model_name, Config.ONNX_QUANTIZATION),
                sample_rate=Config.SAMPLE_RATE,
                channels=Config.CHANNELS,
                # Cohere splits every recording into clips of up to 30 seconds. In a
                # dictation, recognize each full clip while the user still speaks.
                max_buffer_secs=30 if for_file or model_name == cohere.MODEL_ID else 300,
                one_result=not for_file,
            )

        else:
            raise ValueError(f"Unknown service: {self.service_name}")
