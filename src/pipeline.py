import asyncio
import contextlib
import hashlib
import importlib.util
import math
import os
import re
import threading as threading
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import aiohttp
from loguru import logger
from pipecat.frames.frames import (
    ErrorFrame as ErrorFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.workers.runner import WorkerRunner

from src.audio_file_input import FfmpegAudioFileInput as FfmpegAudioFileInput
from src.audio_prepare import (
    prepare_provider_audio_file as prepare_provider_audio_file,
)
from src.config import Config as Config
from src.core.error_diagnostics import exception_diagnostics
from src.core.media_progress import PartProgressCallback
from src.core.provider_audio_formats import (
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    AudioInputFormat,
    ProviderAudioCapabilityError,
    ProviderAudioRouteKind,
    realtime_pcm_preparation_implementation,
    realtime_route_for_provider,
    require_exact_audio_input_format,
    resolve_provider_audio_capabilities,
)
from src.core.provider_capabilities import (
    injects_immediately_in_live_mode as injects_immediately_in_live_mode,
)
from src.core.provider_errors import provider_transport_error
from src.injector import (
    InjectionTargetGuard as InjectionTargetGuard,
    TextInjector as TextInjector,
)
from src.mic_silence_stop import MicSilenceStopObserver
from src.microphone import MicrophoneInput as MicrophoneInput
from src.pipeline_analyzers import (
    LIVE_STT_STOP_END_FRAME_FINALIZES as LIVE_STT_STOP_END_FRAME_FINALIZES,
    LIVE_STT_STOP_PROVIDER_MANUAL as LIVE_STT_STOP_PROVIDER_MANUAL,
    LIVE_STT_STOP_VAD_FLUSH_BEFORE_END as LIVE_STT_STOP_VAD_FLUSH_BEFORE_END,
    _analyzer_warmup_enabled as _analyzer_warmup_enabled,
    _AnalyzerCache as _AnalyzerCache,
    _create_local_smart_turn_analyzer as _create_local_smart_turn_analyzer,
    _create_soniox_smart_turn_processor as _create_soniox_smart_turn_processor,
    _create_vad_analyzer as _create_vad_analyzer,
    _get_cached_mic_resolution as _get_cached_mic_resolution,
    _live_analyzer_diagnostics as _live_analyzer_diagnostics,
    _live_analyzer_requirements as _live_analyzer_requirements,
    _live_recording_gate_needed as _live_recording_gate_needed,
    _live_service_needs_local_vad as _live_service_needs_local_vad,
    _live_service_uses_async_finalization as _live_service_uses_async_finalization,
    _live_service_uses_native_streaming as _live_service_uses_native_streaming,
    _live_stt_stop_strategy as _live_stt_stop_strategy,
    _mic_device_cache_key as _mic_device_cache_key,
    _mic_device_resolution_cache_ttl as _mic_device_resolution_cache_ttl,
    _ordered_live_pipeline_steps as _ordered_live_pipeline_steps,
    _redact_provider_error_text as _redact_provider_error_text,
    _resolve_live_mic_capture_device as _resolve_live_mic_capture_device,
    _resolve_mic_device as _resolve_mic_device,
    _set_cached_mic_resolution as _set_cached_mic_resolution,
    invalidate_mic_device_resolution_cache as invalidate_mic_device_resolution_cache,
)
from src.pipeline_file_runner import _ScriberPipelineFileRunnerMixin
from src.pipeline_live_audio import _ScriberPipelineLiveAudioMixin
from src.pipeline_processors import (
    _GOOGLE_STREAM_ROTATION_SECONDS as _GOOGLE_STREAM_ROTATION_SECONDS,
    LANGUAGE_MAP as LANGUAGE_MAP,
    ConnectionErrorHandlerProcessor as ConnectionErrorHandlerProcessor,
    PipecatVadSpeechObserver as PipecatVadSpeechObserver,
    SegmentedSTTRecordingGate as SegmentedSTTRecordingGate,
    SonioxAsyncProcessor as SonioxAsyncProcessor,
    TranscriptionCallbackProcessor as TranscriptionCallbackProcessor,
    _assemblyai_37_compatible_service_class as _assemblyai_37_compatible_service_class,
    _create_assemblyai_realtime_service as _create_assemblyai_realtime_service,
    _diarized_text_from_frame_result as _diarized_text_from_frame_result,
    _FileCommitFlushFrame as _FileCommitFlushFrame,
    _FileCommitSegmenter as _FileCommitSegmenter,
    _FileProviderErrorProcessor as _FileProviderErrorProcessor,
    _filter_supported_kwargs as _filter_supported_kwargs,
    _format_deepgram_words_with_speakers as _format_deepgram_words_with_speakers,
    _format_speaker_transcript_tokens as _format_speaker_transcript_tokens,
    _google_finalizing_service_class as _google_finalizing_service_class,
    _is_assemblyai_37_streaming_model as _is_assemblyai_37_streaming_model,
    _load_soniox_realtime_classes as _load_soniox_realtime_classes,
    _mistral_segmented_live_model as _mistral_segmented_live_model,
    _pcm16_rms as _pcm16_rms,
    _pipecat_language as _pipecat_language,
    _provider_commit_results as _provider_commit_results,
    _ProviderCommitResults as _ProviderCommitResults,
    _ProviderIngressDrainFrame as _ProviderIngressDrainFrame,
    _ProviderIngressDrainProcessor as _ProviderIngressDrainProcessor,
    _speechmatics_stop_flushing_service_class as _speechmatics_stop_flushing_service_class,
    _word_value as _word_value,
    direct_file_workflow_timeout_seconds as direct_file_workflow_timeout_seconds,
)
from src.pipeline_stt_factory import _ScriberPipelineSttFactoryMixin
from src.runtime.dictation_target import DictationInsertion
from src.runtime.http_response import (
    read_response_json_limited as read_response_json_limited,
    read_response_text_limited as read_response_text_limited,
)
from src.runtime.media_tools import find_media_tool as find_media_tool
from src.runtime.provider_dependencies import (
    import_provider_runtime_module as import_provider_runtime_module,
)
from src.runtime.provider_http import ProviderHttpTransport
from src.runtime.subprocess_utils import (
    communicate_or_kill_on_cancel as communicate_or_kill_on_cancel,
)

_SONIOX_MANUAL_FINALIZE_MESSAGE = '{"type": "finalize"}'
_GROQ_OPENAI_V1_BASE_URL = "https://api.groq.com/openai/v1"
_PROVIDER_INGRESS_DRAIN_SERVICES = frozenset(
    {"azure_mai", "gemini_realtime", "speechmatics_async", "meta_stt", "meta_stt_async"}
)
_PROVIDER_INGRESS_DRAIN_TIMEOUT_SECONDS = 2.0
_PROVIDER_INGRESS_ABORT_TIMEOUT_SECONDS = 2.0
# Services that transcribe only audio a VAD stop closes (realtime commits and
# segmented uploads). A file has no local VAD, so its pipeline closes segments.
_FILE_COMMIT_PERIODIC_SERVICES = frozenset({"openai", "elevenlabs"})
_FILE_COMMIT_FINALIZED_SERVICES = frozenset({"deepgram"})
# ElevenLabs commits on its own after about 36 s and recommends 20-30 s.
_FILE_COMMIT_MIN_SEGMENT_SECONDS = 20.0
_FILE_COMMIT_MAX_SEGMENT_SECONDS = 30.0
_FILE_COMMIT_PAUSE_SECONDS = 0.2
_FILE_COMMIT_PAUSE_RATIO = 0.1
_FILE_COMMIT_SILENCE_RMS = 100.0
# OpenAI rejects commits of less than 100 ms of audio.
_FILE_COMMIT_MIN_TAIL_SECONDS = 0.25
_FILE_COMMIT_FLUSH_TIMEOUT_SECONDS = 10.0
_FILE_COMMIT_RESULT_IDLE_TIMEOUT_SECONDS = 20.0
_FILE_PIPELINE_ABORT_TIMEOUT_SECONDS = 5.0


async def _raise_soniox_status(response: Any, operation: str) -> None:
    """Preserve bounded protocol evidence without logging signed URLs or bodies."""
    if response.status >= 400:
        try:
            body = await read_response_text_limited(response, 64 * 1024)
        except Exception:
            raise provider_transport_error(
                "soniox", operation, status=response.status, code="response_read_failed"
            ) from None
        raise provider_transport_error("soniox", operation, status=response.status, response_body=body)


def _speechmatics_capture_time_wav_enabled() -> bool:
    """Keep Rust WAV opt-in after the installed A/B no-regression check."""

    return os.getenv(
        "SCRIBER_SPEECHMATICS_CAPTURE_TIME_WAV",
        "0",
    ).strip().lower() not in {"0", "false", "no", "off"}


def _rust_capture_wav_plan(
    service_name: str,
    *,
    sample_rate: int,
    channels: int,
    execution_route: Mapping[str, Any] | None,
    candidate_enabled: bool | None = None,
) -> dict[str, Any] | None:
    """Return the production Rust WAV plan for an exact WAV-upload route.

    Speechmatics batch is deliberately the first production consumer. Azure
    MAI and Soniox keep their separately measured preparation controls; this
    must not silently run a second encoder beside those routes.
    """

    if candidate_enabled is None:
        candidate_enabled = _speechmatics_capture_time_wav_enabled()
    if not candidate_enabled:
        return None
    if str(service_name or "").strip().lower() != "speechmatics_async":
        return None
    if not isinstance(execution_route, Mapping):
        return None
    if isinstance(sample_rate, bool) or isinstance(channels, bool):
        return None
    try:
        capability = resolve_provider_audio_capabilities(
            "speechmatics_async",
            "batch_v2",
            "enhanced",
        )
        require_exact_audio_input_format(
            capability,
            AudioInputFormat.WAV_PCM16,
            route_kind=ProviderAudioRouteKind.BATCH,
        )
    except ProviderAudioCapabilityError:
        return None

    default_endpoint = SPEECHMATICS_BATCH_DEFAULT_BASE_URL.rstrip("/")
    expected_endpoint_sha256 = hashlib.sha256(default_endpoint.encode("utf-8")).hexdigest()
    exact_route = {
        "model": "batch-v2",
        "provider_route": capability.route,
        "audio_input_format": AudioInputFormat.WAV_PCM16.value,
        "provider_audio_capability_id": capability.capability_id,
        "provider_audio_capability_revision": capability.revision,
        "audio_selection_mode": "generated",
        "audio_preparation_implementation": "wav_pcm16_file_v1",
        "transport": "direct_upload",
        "provider_endpoint_sha256": expected_endpoint_sha256,
    }
    if any(str(execution_route.get(key) or "").strip() != expected for key, expected in exact_route.items()):
        return None
    if execution_route.get("audio_input_format_verified") is not True:
        return None

    try:
        sample_rate = int(sample_rate)
        channels = int(channels)
    except TypeError, ValueError:
        return None
    if not 8_000 <= sample_rate <= 192_000 or not 1 <= channels <= 16:
        return None
    block_align = channels * 2
    max_pcm_bytes = (64 * 1024 * 1024 // block_align) * block_align
    return {
        "schemaVersion": "1",
        "format": "wav_pcm16",
        "implementation": "wav_pcm16_file_v1",
        "sampleRate": sample_rate,
        "channels": channels,
        "bitsPerSample": 16,
        "queueCapacityFrames": 64,
        "maxPcmBytes": max_pcm_bytes,
    }


def _module_spec_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


_ANALYZER_IMPORT_LOCK = threading.Lock()
_ONNXRUNTIME_SPEC_AVAILABLE = _module_spec_available("onnxruntime")
HAS_SMART_TURN = _ONNXRUNTIME_SPEC_AVAILABLE and _module_spec_available(
    "pipecat.audio.turn.smart_turn.local_smart_turn_v3"
)
HAS_SILERO_VAD = _ONNXRUNTIME_SPEC_AVAILABLE and _module_spec_available("pipecat.audio.vad.silero")


def _load_local_smart_turn_analyzer() -> Any | None:
    """Import LocalSmartTurnAnalyzerV3 lazily after waking ONNX Runtime off the GIL."""

    global HAS_SMART_TURN
    if "LocalSmartTurnAnalyzerV3" in globals():
        return globals()["LocalSmartTurnAnalyzerV3"]
    with _ANALYZER_IMPORT_LOCK:
        if "LocalSmartTurnAnalyzerV3" in globals():
            return globals()["LocalSmartTurnAnalyzerV3"]
        try:
            from src.runtime.onnx_import import load_onnxruntime

            load_onnxruntime()
            from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import (
                LocalSmartTurnAnalyzerV3 as analyzer_cls,
            )

            globals()["LocalSmartTurnAnalyzerV3"] = analyzer_cls
            HAS_SMART_TURN = True
            return analyzer_cls
        except ImportError:
            globals()["LocalSmartTurnAnalyzerV3"] = None
            HAS_SMART_TURN = False
            logger.debug("Optional Pipecat LocalSmartTurnAnalyzerV3 is not available")
            return None


def _load_silero_vad_analyzer() -> Any | None:
    """Import SileroVADAnalyzer lazily after waking ONNX Runtime off the GIL."""

    global HAS_SILERO_VAD
    if "SileroVADAnalyzer" in globals():
        return globals()["SileroVADAnalyzer"]
    with _ANALYZER_IMPORT_LOCK:
        if "SileroVADAnalyzer" in globals():
            return globals()["SileroVADAnalyzer"]
        try:
            from src.runtime.onnx_import import load_onnxruntime

            load_onnxruntime()
            from pipecat.audio.vad.silero import SileroVADAnalyzer as analyzer_cls

            globals()["SileroVADAnalyzer"] = analyzer_cls
            HAS_SILERO_VAD = True
            return analyzer_cls
        except Exception:
            globals()["SileroVADAnalyzer"] = None
            HAS_SILERO_VAD = False
            logger.warning("Silero VAD not available; segmented STT may produce no transcripts")
            return None


async def _load_live_analyzers(*, silero: bool, smart_turn: bool) -> None:
    """Import what the recording needs on a thread. The first import takes most of a second."""
    for needed, name, load in (
        (silero, "SileroVADAnalyzer", _load_silero_vad_analyzer),
        (smart_turn, "LocalSmartTurnAnalyzerV3", _load_local_smart_turn_analyzer),
    ):
        if needed and name not in globals():
            # The construction that follows reports what is unavailable.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(load)


def __getattr__(name: str) -> Any:
    if name == "SileroVADAnalyzer":
        return _load_silero_vad_analyzer()
    if name == "LocalSmartTurnAnalyzerV3":
        return _load_local_smart_turn_analyzer()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ScriberPipeline(
    _ScriberPipelineLiveAudioMixin,
    _ScriberPipelineSttFactoryMixin,
    _ScriberPipelineFileRunnerMixin,
):
    def __init__(
        self,
        service_name=Config.DEFAULT_STT_SERVICE,
        on_status_change=None,
        on_audio_level=None,
        on_transcription: Callable[[str, bool], None] | None = None,
        on_text_injected: Callable[[str], None] | None = None,
        on_injection_marker: Callable[..., None] | None = None,
        on_progress: Callable[[str], None] | None = None,
        on_mic_ready: Callable[[], None] | None = None,
        on_last_audio_chunk_sent: Callable[[], None] | None = None,
        on_audio_start_marker: Callable[..., None] | None = None,
        on_provider_replay_fixture_consumed: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        mic_prewarm_manager=None,
        enable_speaker_diarization: bool = False,
        direct_file_speaker_diarization: bool | None = None,
        text_injection_enabled: bool = True,
        execution_route: Mapping[str, Any] | None = None,
        direct_file_expected_duration_seconds: float | None = None,
        injection_target_guard: InjectionTargetGuard | DictationInsertion | None = None,
        injection_method_override: str | None = None,
        azure_mai_raw_transport=None,
        azure_mai_capture_time_mp3_enabled: bool | None = None,
        speechmatics_batch_raw_transport=None,
        speechmatics_capture_time_wav_enabled: bool | None = None,
        on_provider_response_complete: Callable[[], None] | None = None,
        soniox_replay_url: str | None = None,
        soniox_replay_final_message_sha256: str | None = None,
        on_soniox_last_final_token_received: Callable[[], None] | None = None,
        soniox_replay_model: str | None = None,
        provider_http_transport: ProviderHttpTransport | None = None,
        on_silence_timeout: Callable[[], None] | None = None,
        on_capture_stopped: Callable[[], Awaitable[None]] | None = None,
        transcription_checkpoint: Any | None = None,
        on_part_progress: PartProgressCallback | None = None,
    ):
        self.service_name = service_name
        self.on_status_change = on_status_change
        self.on_audio_level = on_audio_level
        self.on_silence_timeout = on_silence_timeout
        self.on_capture_stopped = on_capture_stopped
        self._capture_stopped_notified = False
        self._capture_stop_drained = False
        self._capture_stop_failed = False
        self._silence_stop_observer: MicSilenceStopObserver | None = None
        self.on_transcription = on_transcription
        self.on_text_injected = on_text_injected
        self.on_injection_marker = on_injection_marker
        self.on_progress = on_progress
        self.on_part_progress = on_part_progress
        self.on_mic_ready = on_mic_ready
        self.on_last_audio_chunk_sent = on_last_audio_chunk_sent
        self.on_audio_start_marker = on_audio_start_marker
        self.on_provider_replay_fixture_consumed = on_provider_replay_fixture_consumed
        self.on_error = on_error
        self.mic_prewarm_manager = mic_prewarm_manager
        self.enable_speaker_diarization = bool(enable_speaker_diarization)
        # Direct file jobs enable diarization by default. Meeting finalization
        # explicitly enables it for every canonical track because several
        # people can share either the microphone or system-audio source.
        self.direct_file_speaker_diarization = (
            True if direct_file_speaker_diarization is None else bool(direct_file_speaker_diarization)
        )
        self.text_injection_enabled = bool(text_injection_enabled)
        self.injection_target_guard = injection_target_guard
        self.injection_method_override = str(injection_method_override or "").strip().lower() or None
        self.azure_mai_raw_transport = azure_mai_raw_transport
        self.azure_mai_capture_time_mp3_enabled = azure_mai_capture_time_mp3_enabled
        self.speechmatics_batch_raw_transport = speechmatics_batch_raw_transport
        self.on_provider_response_complete = on_provider_response_complete
        self.soniox_replay_url = str(soniox_replay_url or "").strip() or None
        self.soniox_replay_final_message_sha256 = str(soniox_replay_final_message_sha256 or "").strip().lower() or None
        self.on_soniox_last_final_token_received = on_soniox_last_final_token_received
        self.soniox_replay_model = str(soniox_replay_model or "").strip() or None
        self._provider_replay_capture_enabled = bool(
            self.azure_mai_raw_transport is not None
            or self.speechmatics_batch_raw_transport is not None
            or self.soniox_replay_url is not None
        )
        self.provider_http_transport = provider_http_transport
        self._speechmatics_capture_time_wav_enabled = (
            _speechmatics_capture_time_wav_enabled()
            if speechmatics_capture_time_wav_enabled is None
            else bool(speechmatics_capture_time_wav_enabled)
        )
        if self.speechmatics_batch_raw_transport is not None and not callable(self.speechmatics_batch_raw_transport):
            raise ValueError("Speechmatics replay transport must be callable")
        replay_parts = (
            self.soniox_replay_url,
            self.soniox_replay_final_message_sha256,
            self.on_soniox_last_final_token_received,
            self.soniox_replay_model,
        )
        if any(part is not None for part in replay_parts):
            if not all(part is not None for part in replay_parts):
                raise ValueError("Soniox replay configuration must be complete")
            if not re.fullmatch(
                r"ws://127\.0\.0\.1:[1-9][0-9]{0,4}/transcribe-websocket",
                self.soniox_replay_url or "",
            ):
                raise ValueError("Soniox replay URL must be an IPv4 loopback endpoint")
            port_text = (self.soniox_replay_url or "").split(":", 2)[-1].split("/", 1)[0]
            if int(port_text) > 65535:
                raise ValueError("Soniox replay URL port is invalid")
            if not re.fullmatch(
                r"[0-9a-f]{64}",
                self.soniox_replay_final_message_sha256 or "",
            ):
                raise ValueError("Soniox replay final-message digest is invalid")
            if not callable(self.on_soniox_last_final_token_received):
                raise ValueError("Soniox replay receive callback is required")
            if self.soniox_replay_model != Config.DEFAULT_SONIOX_RT_MODEL:
                raise ValueError(f"Soniox replay model must be {Config.DEFAULT_SONIOX_RT_MODEL}")
        # File/YouTube/meeting jobs pass a persisted immutable route here.  Live
        # dictation intentionally keeps ``None`` and continues to read current
        # settings at session start.
        self.execution_route = dict(execution_route) if execution_route is not None else None
        self.transcription_checkpoint = transcription_checkpoint
        try:
            expected_duration = float(direct_file_expected_duration_seconds or 0.0)
        except TypeError, ValueError:
            expected_duration = 0.0
        self.direct_file_expected_duration_seconds = (
            expected_duration if math.isfinite(expected_duration) and expected_duration > 0.0 else 0.0
        )
        self.pipeline: Any | None = None
        self.task: PipelineWorker | None = None
        self.runner: WorkerRunner | None = None
        self.audio_input = None
        # Native producer ownership is separate from provider/pipeline
        # finalization.  ``None`` is intentionally fail closed.
        self._native_audio_stop_confirmation: bool | None = True
        self._provider_ingress_drain_processor: _ProviderIngressDrainProcessor | None = None
        self._provider_replay_capture_attestation: dict[str, Any] | None = None
        self._vad_observer: PipecatVadSpeechObserver | None = None
        self.is_active = False
        self._terminal_error: str | None = None
        self._last_error_diagnostics: dict[str, Any] = {}
        self._audio_cleanup_lock = asyncio.Lock()
        self._mic_prewarm_handoff_prepared = False
        self._mic_prewarm_handoff_resumed = False
        self._start_done = asyncio.Event()
        self._start_done.set()
        self._final_transcription_received = asyncio.Event()
        self._final_transcription_generation = 0
        self._last_final_transcription_at = 0.0
        self._provider_request_started = False
        self._provider_request_state = "not_started"
        # Provider-native timing/diarization data for meeting finalization.
        # It remains process-local and is not exposed through the REST API.
        self.last_structured_transcript_payload: dict[str, Any] | None = None

    def _execution_value(self, key: str, fallback: Any) -> Any:
        route = self.execution_route
        if route is not None and key in route:
            return route[key]
        return fallback

    @contextlib.asynccontextmanager
    async def _provider_session(self):
        """Yield the app-owned provider pool, with an isolated test fallback.

        Production controller paths inject :class:`ProviderHttpTransport` so
        sequential dictations reuse DNS/TCP/TLS state.  Directly constructed
        pipelines in focused tests retain their historical owned-session
        behavior and close it deterministically.
        """

        if self.service_name == "onnx_local":
            from src.onnx_stt import model_session

            # The runner owns this lease through its final buffered flush, even
            # after the controller detaches the stopping pipeline. No HTTP pool.
            self.onnx_model_name = self._execution_model(Config.ONNX_MODEL)
            with model_session(self.onnx_model_name):
                yield None
            return

        if self.provider_http_transport is not None:

            def on_http_marker(name: str, *, timestamp_ns: int | None = None) -> None:
                if name == "request_started":
                    self._provider_request_state = "request_started"
                elif name == "first_request_chunk_sent":
                    self._provider_request_started = True
                    self._provider_request_state = "bytes_may_have_been_sent"
                elif name == "response_headers_received":
                    self._provider_request_started = True
                    self._provider_request_state = "response_received"
                elif name == "first_response_chunk_received":
                    self._provider_request_started = True
                    self._provider_request_state = "response_body_received"
                callback = self.on_audio_start_marker
                if callable(callback):
                    try:
                        callback(name, timestamp_ns=timestamp_ns)
                    except TypeError:
                        callback(name)

            yield await self.provider_http_transport.session_view(
                provider=self.service_name,
                marker=on_http_marker,
            )
            return
        # Focused tests and non-controller callers may construct a pipeline
        # without the application transport.  There is no first-body trace in
        # that compatibility path, so cross the boundary conservatively before
        # handing a session to any remote adapter.
        self.mark_provider_request_may_be_committed()
        async with aiohttp.ClientSession() as session:
            yield session

    def _execution_language(self) -> str:
        return str(self._execution_value("language", Config.LANGUAGE) or "")

    def _execution_selected_language(self) -> str | None:
        value = self._execution_language().strip()
        return None if not value or value.lower() == "auto" else value

    def _execution_pipecat_language(self) -> Language | str | None:
        """Return the frozen language in the shape Pipecat settings accept.

        Background jobs must not consult mutable ``Config.LANGUAGE`` after
        their execution route has been selected.  Live sessions have no
        execution route and retain the existing configuration fallback.
        """

        value = self._execution_selected_language()
        if value is None:
            return None
        normalized = value.strip().lower().replace("_", "-")
        return LANGUAGE_MAP.get(normalized) or LANGUAGE_MAP.get(normalized.split("-", 1)[0]) or value

    def _execution_custom_vocab(self) -> str:
        return str(self._execution_value("custom_vocab", Config.CUSTOM_VOCAB) or "")

    def _execution_model(self, fallback: str) -> str:
        value = str(self._execution_value("model", fallback) or "").strip()
        return value or fallback

    def _execution_provider_region(self, fallback: str) -> str:
        value = str(self._execution_value("provider_region", fallback) or "").strip()
        return value or str(fallback or "").strip()

    def _bind_execution_provider_endpoint(self, endpoint_identity: str) -> str:
        """Verify the endpoint used now against the frozen privacy-safe hash."""

        normalized = str(endpoint_identity or "").strip().rstrip("/")
        expected = str(self._execution_value("provider_endpoint_sha256", "") or "").strip().lower()
        if expected:
            actual = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            if actual != expected:
                raise RuntimeError("Provider endpoint no longer matches the frozen execution route")
        return normalized

    def mark_provider_result_durable(self) -> None:
        """Advance the local request state after durable stage persistence."""

        if self._provider_request_state in {
            "response_received",
            "response_body_received",
            "result_received",
        }:
            self._provider_request_state = "result_durable"

    def mark_provider_request_may_be_committed(self) -> None:
        """Conservatively cross the remote-acceptance boundary.

        Pipecat-owned transports (notably Google Speech V2 and Groq's
        OpenAI-compatible transcription client) do not use the app-owned
        ``aiohttp`` session and therefore cannot emit its request-body trace
        marker.  File jobs call this immediately before the real pipeline can
        feed audio to those clients.  Local ONNX work never crosses a remote
        boundary and deliberately remains retryable.
        """

        if self.service_name == "onnx_local":
            return
        self._provider_request_started = True
        self._provider_request_state = "bytes_may_have_been_sent"

    def _require_exact_provider_request_contract(
        self,
        *,
        provider: str,
        default_route: str,
        default_model: str,
        route_kind: ProviderAudioRouteKind,
        audio_input_format: AudioInputFormat,
        transport: str,
        preparation_implementation: str,
    ) -> str:
        """Validate one frozen provider request before constructing its client.

        Google and Groq are Pipecat-owned transports, so the generic direct-file
        preparation boundary cannot validate them later.  Bind their exact API
        route/model and the representation Pipecat actually puts on the wire at
        service construction instead.  A persisted route from an older or
        unknown implementation is rejected before credentials or audio reach a
        provider.
        """

        route_snapshot = self.execution_route
        if route_snapshot is None:
            route = default_route
            model = default_model
        else:
            route = str(route_snapshot.get("provider_route") or "").strip()
            model = str(route_snapshot.get("model") or "").strip()
            if not route or not model:
                raise ProviderAudioCapabilityError("Frozen provider request is missing its exact route or model.")

        capability = resolve_provider_audio_capabilities(provider, route, model)
        if capability.route_kind != route_kind or route != capability.route or model != capability.model_family:
            raise ProviderAudioCapabilityError("Frozen provider request does not match the exact active API contract.")
        require_exact_audio_input_format(
            capability,
            audio_input_format,
            route_kind=route_kind,
        )

        if route_snapshot is not None:
            expected = {
                "provider_audio_capability_id": capability.capability_id,
                "provider_audio_capability_revision": capability.revision,
                "audio_input_format": audio_input_format.value,
                "audio_input_format_verified": True,
                "audio_selection_mode": "generated",
                "audio_preparation_implementation": preparation_implementation,
                "transport": transport,
            }
            if any(route_snapshot.get(key) != value for key, value in expected.items()):
                raise ProviderAudioCapabilityError(
                    "Frozen provider request metadata does not match the active API contract."
                )
        return model

    def _require_realtime_pcm_request_contract(
        self,
        *,
        provider: str,
        default_model: str,
    ) -> str:
        """Bind one streaming-only background route to its exact PCM client."""

        route = realtime_route_for_provider(provider)
        implementation = realtime_pcm_preparation_implementation(provider)
        if not route or not implementation:
            raise ProviderAudioCapabilityError("Realtime provider has no active exact PCM request contract.")
        return self._require_exact_provider_request_contract(
            provider=provider,
            default_route=route,
            default_model=default_model,
            route_kind=ProviderAudioRouteKind.REALTIME,
            audio_input_format=AudioInputFormat.RAW_PCM16,
            transport="decoded_pcm",
            preparation_implementation=implementation,
        )

    def _direct_file_batch_timeout_seconds(self) -> float:
        """Bound a provider request/job budget while retaining the 15-minute floor."""
        duration = self.direct_file_expected_duration_seconds
        return min(14_400.0, max(900.0, 300.0 + duration * 0.5))

    def _direct_file_upload_timeout_seconds(self) -> float:
        """Allow long compressed meeting tracks to upload over modest connections."""
        duration = self.direct_file_expected_duration_seconds
        return min(3_600.0, max(300.0, 120.0 + duration / 12.0))

    def _direct_file_poll_timeout_seconds(self) -> float:
        """Bound asynchronous provider polling while supporting five-hour inputs."""
        duration = self.direct_file_expected_duration_seconds
        return min(14_400.0, max(600.0, 300.0 + duration * 0.5))

    def _direct_file_workflow_timeout_seconds(self, *, minimum_seconds: float = 600.0) -> float:
        return direct_file_workflow_timeout_seconds(
            self.direct_file_expected_duration_seconds,
            minimum_seconds=minimum_seconds,
        )

    def _record_terminal_error(self, error_msg: str) -> None:
        normalized = str(error_msg or "").strip()
        if normalized and not self._terminal_error:
            self._terminal_error = normalized

    def last_error_diagnostics(self) -> dict[str, Any]:
        """Return sanitized failure evidence before controller cleanup clears capture."""
        details = dict(self._last_error_diagnostics)
        startup_diagnostics = getattr(self.audio_input, "startup_diagnostics", None)
        if callable(startup_diagnostics):
            # Diagnostics must never prevent the error callback from stopping
            # native capture, including when the failed source is half-built.
            with contextlib.suppress(Exception):
                details["audio_start"] = startup_diagnostics()
                self._last_error_diagnostics["audio_start"] = details["audio_start"]
        return details

    async def _handle_pipeline_error(self, task, frame) -> None:
        error_msg = str(frame.error) if hasattr(frame, "error") else str(frame)
        error = getattr(frame, "exception", None)
        self._last_error_diagnostics.update(exception_diagnostics(error if isinstance(error, Exception) else error_msg))
        self._record_terminal_error(error_msg)
        logger.bind(meta=self.last_error_diagnostics()).error("Pipeline processing failed")
        if self.on_error:
            self.on_error(error_msg)
        if "timeout" in error_msg.lower() or "handshake" in error_msg.lower():
            await task.cancel(reason="pipeline transport failed")

    def _mark_final_transcription_received(self) -> None:
        self._final_transcription_generation += 1
        self._last_final_transcription_at = time.monotonic()
        self._final_transcription_received.set()

    async def start(self):
        # Ensure any previous task is cleaned up
        if self.task and not self.task.has_finished():
            logger.warning("Starting new pipeline but previous task still active - cancelling...")
            try:
                await self.task.cancel()
                if self.runner:
                    await self.runner.cancel()
            except Exception:
                pass
            self.task = None

        if self.is_active:
            return
        logger.info(f"Starting Scriber Pipeline with {self.service_name}")
        self._provider_request_started = False
        self._provider_request_state = "not_started"
        self._provider_replay_capture_attestation = None
        self._terminal_error = None
        self._last_error_diagnostics = {}
        self._vad_observer = None
        self._silence_stop_observer = None
        self._capture_stopped_notified = False
        self._capture_stop_drained = False
        self._capture_stop_failed = False
        self._provider_ingress_drain_processor = None
        self._final_transcription_received.clear()
        self._start_done.clear()
        try:
            async with self._provider_session() as session:
                prewarm_active = bool(
                    self.mic_prewarm_manager is not None and getattr(self.mic_prewarm_manager, "is_active", False)
                )
                use_prewarm_for_capture = bool(Config.MIC_ALWAYS_ON or prewarm_active)

                # Construct audio_input FIRST and kick off prewarm capture
                # promotion concurrently with Pipecat/VAD setup so the first
                # audio frame lands within ~5-10 ms of activation.
                capture_device, capture_device_from_warm_lease = _resolve_live_mic_capture_device(
                    self.mic_prewarm_manager
                )
                audio_input = MicrophoneInput(
                    sample_rate=(48_000 if self._provider_replay_capture_enabled else Config.SAMPLE_RATE),
                    channels=Config.CHANNELS,
                    block_size=Config.MIC_BLOCK_SIZE,
                    device=capture_device,
                    fresh_device_resolver=(
                        (lambda: _resolve_mic_device(Config.MIC_DEVICE)) if capture_device_from_warm_lease else None
                    ),
                    keep_alive=use_prewarm_for_capture,
                    prewarm_manager=self.mic_prewarm_manager,
                    on_audio_level=self.on_audio_level,
                    on_ready=self.on_mic_ready,
                    on_last_audio_chunk_sent=self.on_last_audio_chunk_sent,
                    on_start_marker=self.on_audio_start_marker,
                    on_provider_replay_fixture_consumed=(self.on_provider_replay_fixture_consumed),
                    capture_audio_preparation=_rust_capture_wav_plan(
                        self.service_name,
                        sample_rate=(48_000 if self._provider_replay_capture_enabled else Config.SAMPLE_RATE),
                        channels=Config.CHANNELS,
                        execution_route=self.execution_route,
                        candidate_enabled=(self._speechmatics_capture_time_wav_enabled),
                    ),
                    on_capture_wav_artifact=self._adopt_capture_wav_artifact,
                )
                self._native_audio_stop_confirmation = None
                self.audio_input = audio_input
                pre_start_task: asyncio.Task[None] | None = None
                if (
                    prewarm_active
                    and not self._provider_replay_capture_enabled
                    and callable(getattr(audio_input, "pre_start_capture", None))
                ):
                    pre_start_task = asyncio.create_task(
                        audio_input.pre_start_capture(),
                        name="mic_pre_start_capture",
                    )
                    # Yield immediately so pre_start_capture() submits the Rust
                    # prewarm promotion IPC on a worker thread BEFORE synchronous
                    # STT/VAD/Pipecat construction runs on the event loop.
                    await asyncio.sleep(0)

                try:
                    stt_service = self._create_stt_service(session)
                    if callable(prepare := getattr(stt_service, "prepare_for_dictation", None)):
                        prepare(
                            # Only the app-owned session outlives this recording.
                            # Shutdown drains these tasks before it closes that session.
                            cleanup_tasks=(
                                _AnalyzerCache._cleanup_task_supervisor
                                if self.provider_http_transport is not None
                                else None
                            )
                        )
                    if self._requires_provider_ingress_audio_drain():
                        self._provider_ingress_drain_processor = _ProviderIngressDrainProcessor()
                    self._log_stt_runtime_configuration(workload="live_mic")

                    vad_analyzer = None
                    # The Settings switch is the master opt-in for local Silero VAD
                    # on segmented/async routes. Provider-native streams always keep
                    # it detached so local pauses cannot force provider commits.
                    needs_vad, uses_smart_turn = _live_analyzer_requirements(
                        self.service_name,
                        segmented_service=isinstance(stt_service, SegmentedSTTService),
                        provider_replay=self.soniox_replay_url is not None,
                    )

                    await _load_live_analyzers(
                        silero=needs_vad or (Config.MIC_AUTO_STOP_ENABLED and self.on_silence_timeout is not None),
                        smart_turn=uses_smart_turn,
                    )
                    if needs_vad:
                        vad_analyzer = _create_vad_analyzer(
                            quiet_mic=(
                                self.service_name == "onnx_local"
                                or _live_service_uses_async_finalization(self.service_name)
                            )
                        )
                        if not vad_analyzer:
                            logger.warning(
                                "VAD analyzer required but not available; transcripts may not finalize properly."
                            )

                    vad_processor = VADProcessor(vad_analyzer=vad_analyzer) if vad_analyzer is not None else None
                    self._silence_stop_observer = self._create_silence_stop_observer()
                    smart_turn_processor = None
                    if uses_smart_turn:
                        if vad_processor is None:
                            logger.warning("SmartTurn V3 disabled for this recording because Silero VAD is unavailable")
                        else:
                            smart_turn_processor = _create_soniox_smart_turn_processor()
                            if smart_turn_processor is None:
                                logger.warning("SmartTurn V3 is unavailable for this recording")
                except BaseException:
                    if pre_start_task is not None:
                        pre_start_task.cancel()
                        with contextlib.suppress(BaseException):
                            await pre_start_task
                    raise

                inject_immediately = (
                    True
                    if self.soniox_replay_url is not None
                    else injects_immediately_in_live_mode(self.service_name)
                    and not (self.service_name == "soniox" and Config.SONIOX_MODE == "async")
                )
                text_injector = TextInjector(
                    inject_immediately=inject_immediately,
                    enabled=self.text_injection_enabled,
                    on_injected=self.on_text_injected,
                    on_injection_marker=self.on_injection_marker,
                    target_guard=self.injection_target_guard,
                    injection_method=self.injection_method_override,
                )
                self.text_injector = text_injector
                needs_soniox_realtime_final_signal = self.service_name == "soniox" and (
                    self.soniox_replay_url is not None or Config.SONIOX_MODE != "async"
                )
                transcript_cb = (
                    TranscriptionCallbackProcessor(
                        self.on_transcription,
                        enable_speaker_diarization=self.enable_speaker_diarization,
                        on_final_transcription=self._mark_final_transcription_received,
                    )
                    if (self.on_transcription or needs_soniox_realtime_final_signal)
                    else None
                )

                # Create cleanup callback to stop microphone on connection errors
                def sync_cleanup():
                    """Stop accepting frames without blocking Pipecat's loop.

                    Native WASAPI shutdown is owned by the serialized async
                    pipeline stop.  Calling it here can block the event loop on
                    the device guard and shell IPC exactly when an error must be
                    broadcast promptly.
                    """
                    if self.audio_input:
                        try:
                            request_stop = getattr(
                                self.audio_input,
                                "request_stop_from_external_error",
                                None,
                            )
                            if callable(request_stop):
                                request_stop(reason="provider_connection_error")
                            else:
                                self.audio_input._running = False
                        except Exception as e:
                            logger.debug(f"Sync cleanup warning: {e}")

                # Error handler to catch connection errors right after STT service
                error_handler = ConnectionErrorHandlerProcessor(
                    on_error=self.on_error,
                    cleanup_callback=sync_cleanup,
                    on_provider_error=self._record_terminal_error,
                )

                # Providers that normally consume local VAD boundaries still
                # need one deterministic turn when Silero is off. The same gate
                # synthesizes that recording-wide start/stop pair, preserving
                # provider finalization without loading a model.
                segmented_provider = isinstance(stt_service, SegmentedSTTService)
                stop_strategy = _live_stt_stop_strategy(
                    self.service_name,
                    segmented_service=segmented_provider,
                )
                needs_recording_gate = _live_recording_gate_needed(
                    self.service_name,
                    segmented_service=segmented_provider,
                    vad_attached=vad_processor is not None,
                )
                segmented_gate = (
                    SegmentedSTTRecordingGate(
                        vad_segmentation_enabled=bool(Config.SEGMENT_SPEECH_WITH_VAD and vad_processor is not None),
                        stop_strategy=stop_strategy,
                    )
                    if needs_recording_gate
                    else None
                )
                analyzer_diagnostics = _live_analyzer_diagnostics(
                    vad_processor=vad_processor,
                    segmented_gate=segmented_gate,
                    segmented_provider=segmented_provider,
                    native_realtime_provider=_live_service_uses_native_streaming(self.service_name),
                    stop_strategy=stop_strategy,
                    smart_turn_processor=smart_turn_processor,
                )
                logger.bind(
                    component="pipeline",
                    event="live_mic.analyzers.configured",
                    workflow="live_mic",
                    stage="analyzer_configuration",
                    provider=self.service_name,
                    meta=analyzer_diagnostics,
                ).info(
                    "Live mic analyzer configuration: Silero setting={}, "
                    "attached={}, effective={}; available={}; native realtime={}; "
                    "recording gate={}; synthetic boundary={}; segmented provider={}; stop strategy={}; "
                    "Smart Turn attached={}",
                    analyzer_diagnostics["sileroVadSettingEnabled"],
                    analyzer_diagnostics["sileroVadAttached"],
                    analyzer_diagnostics["sileroVadEffectiveEnabled"],
                    analyzer_diagnostics["sileroVadAvailable"],
                    analyzer_diagnostics["nativeRealtimeProvider"],
                    analyzer_diagnostics["recordingGateAttached"],
                    analyzer_diagnostics["syntheticRecordingBoundary"],
                    analyzer_diagnostics["segmentedProvider"],
                    analyzer_diagnostics["stopStrategy"],
                    analyzer_diagnostics["smartTurnAttached"],
                )

                if vad_processor is not None:
                    self._vad_observer = PipecatVadSpeechObserver(enabled=True)
                steps = _ordered_live_pipeline_steps(
                    audio_input=self.audio_input,
                    vad_processor=vad_processor,
                    vad_observer=self._vad_observer,
                    segmented_gate=segmented_gate,
                    stt_service=stt_service,
                    smart_turn_processor=smart_turn_processor,
                    error_handler=error_handler,
                    transcript_callback=transcript_cb,
                    text_injector=text_injector,
                    provider_ingress_drain=(self._provider_ingress_drain_processor),
                    silence_stop_observer=self._silence_stop_observer,
                )

                self.pipeline = Pipeline(steps)
                self.task = PipelineWorker(
                    self.pipeline,
                    params=PipelineParams(),
                    # Scriber does not expose RTVI or Pipecat turn-tracking. Keep
                    # those framework processors out of every live task so they
                    # cannot add per-frame work or retain unused conversation state.
                    enable_rtvi=False,
                    enable_turn_tracking=False,
                    check_dangling_tasks=False,  # suppress false-positive dangling task warnings (e.g., Soniox keepalive)
                    # Pipecat cancels a worker after 300 s without transcription
                    # or VAD speech frames. A whole-recording upload emits its
                    # first final only after stop, so that would discard long
                    # dictations; the controller owns the recording lifetime.
                    idle_timeout_secs=None,
                )

                # Register error handler to catch non-fatal errors (e.g., Soniox websocket timeout)
                if self.on_error:

                    @self.task.event_handler("on_pipeline_error")
                    async def handle_pipeline_error(task, frame):
                        await self._handle_pipeline_error(task, frame)

                # Disable signal handling because runner executes in background thread
                self.runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
                await self.runner.add_workers(self.task)
                if pre_start_task is not None:
                    await pre_start_task
                self.is_active = True

                if self.on_status_change:
                    self.on_status_change("Listening")

                await self.runner.run()

        except (ValueError, ImportError) as e:
            logger.error("Configuration error (error_type={})", type(e).__name__)
            self._record_terminal_error(str(e))
            self.is_active = False
            if self.on_status_change:
                self.on_status_change(f"Error: {e}")
            raise
        except Exception as e:
            logger.error(f"Error starting pipeline: {e}")
            self._record_terminal_error(str(e))
            self.is_active = False
            if self.on_status_change:
                self.on_status_change("Error")
            raise
        finally:
            # Ensure stop() can always unblock, even if start() exits due to an error or cancellation.
            self.is_active = False
            await self._cleanup_audio_input()
            # Break Pipecat processor/worker reference cycles immediately so
            # session objects never accumulate across repeated dictations.
            self._break_pipeline_cycles()
            # Refill only after the Pipecat runner and physical capture have
            # completed teardown. The cleaned session analyzers stay owned by
            # the old pipeline and are never returned to this warmup pool.
            if _analyzer_warmup_enabled():
                needs_vad, uses_smart_turn = _live_analyzer_requirements(
                    self.service_name,
                    provider_replay=self.soniox_replay_url is not None,
                )
                _AnalyzerCache.request_background_replenish(
                    include_vad=bool(needs_vad or Config.MIC_AUTO_STOP_ENABLED),
                    include_smart_turn=uses_smart_turn,
                )
            self._start_done.set()

        # A runner may finish without stop() owning its teardown. Preserve a
        # failed capture drain as the task's result so the controller cannot
        # classify that completion as a successful recording.
        if self._capture_stop_failed:
            raise RuntimeError(self._terminal_error)

    async def stop(self, timeout_secs: float | None = None):
        # The accepted stop already pinned the destination. Do not wait for
        # native capture shutdown or a slow provider drain to send ready words.
        injector = getattr(self, "text_injector", None)
        if isinstance(injector, TextInjector):
            injector.release_realtime_finals()
        if self._silence_stop_observer is not None:
            self._silence_stop_observer.disarm()
        if self.task and self.task.has_finished():
            self.is_active = False
            if self.on_status_change:
                self.on_status_change("Error" if self._terminal_error else "Stopped")
            await self._cleanup_audio_input()
            if self._terminal_error:
                raise RuntimeError(self._terminal_error)
            return
        if not self.is_active:
            await self._cleanup_audio_input()
            if self._terminal_error:
                raise RuntimeError(self._terminal_error)
            return
        logger.info("Stopping Scriber Pipeline")

        is_soniox_async = self.service_name == "soniox_async" or (
            self.service_name == "soniox" and self.soniox_replay_url is None and Config.SONIOX_MODE == "async"
        )
        is_async_finalization = (
            False if self.soniox_replay_url is not None else _live_service_uses_async_finalization(self.service_name)
        )
        if self.on_status_change:
            self.on_status_change("Transcribing..." if is_async_finalization else "Stopping...")

        requires_pre_endframe_finalization = self._requires_pre_endframe_stt_finalization()
        provider_ingress_audio_input = self.audio_input
        # Counted right before each commit, so only its own answer ends the wait.
        commit_results = self._stt_commit_results()
        if requires_pre_endframe_finalization:
            final_generation_before_commit = self._final_transcription_generation
            await self._stop_audio_capture_for_segmented_finalization()
            await self._abort_if_capture_stop_failed()
            await self._await_provider_ingress_audio_drain(provider_ingress_audio_input)
            await self._notify_capture_stopped()
            settled_before_commit = commit_results.settled if commit_results is not None else 0
            boundary_flushed = await self._flush_segmented_stt_buffers()
            await self._await_async_vad_commit_final(
                after_generation=final_generation_before_commit,
                final_response_pending=boundary_flushed,
                commit_results=commit_results,
                settled_before=settled_before_commit,
            )
            await self._cleanup_audio_input()
        else:
            final_generation_before_commit = self._final_transcription_generation
            final_response_pending = self._local_vad_final_response_pending()
            # Hand active capture back to the app-level idle prewarm before
            # closing this session. With MIC_ALWAYS_ON the native layer starts
            # the replacement WASAPI client first, so the Windows privacy light
            # remains continuous while transcription finalizes.
            await self._cleanup_audio_input()
            await self._abort_if_capture_stop_failed()
            await self._await_provider_ingress_audio_drain(provider_ingress_audio_input)
            await self._notify_capture_stopped()
            settled_before_commit = commit_results.settled if commit_results is not None else 0
            boundary_flushed = await self._flush_live_vad_finalization_turn()
            await self._await_async_vad_commit_final(
                after_generation=final_generation_before_commit,
                final_response_pending=(final_response_pending or boundary_flushed),
                commit_results=commit_results,
                settled_before=settled_before_commit,
            )

        # For Soniox real-time: send stop_recording and wait for final tokens BEFORE pipeline shutdown.
        # This ensures all spoken audio is transcribed and injected before we close.
        is_soniox_rt = self.service_name == "soniox" and not is_soniox_async
        soniox_manual_stop_done = False
        if is_soniox_rt and self.pipeline and hasattr(self.pipeline, "_processors"):
            for step in self.pipeline._processors:
                if step.__class__.__name__ == "SonioxSTTService":
                    try:
                        from websockets.protocol import State

                        websocket = getattr(step, "_websocket", None)

                        # Log diagnostics about the connection state
                        audio_bytes_sent = getattr(step, "_audio_bytes_sent", 0)
                        logger.debug(f"Soniox stop: audio_bytes_sent={audio_bytes_sent}")

                        # Wait for websocket to be ready if it's still connecting
                        if websocket:
                            wait_start = asyncio.get_running_loop().time()
                            # Polling is intentional: websockets exposes
                            # connection state as an enum, not an event.
                            while (  # noqa: ASYNC110
                                websocket.state not in (State.OPEN, State.CLOSED)
                                and (asyncio.get_running_loop().time() - wait_start) < 2.0
                            ):
                                await asyncio.sleep(0.005)

                        if websocket and websocket.state is State.OPEN:
                            # Wait for any pending audio to be sent before requesting finalization
                            # The STT service might have buffered audio that hasn't been sent yet
                            audio_queue = getattr(step, "_audio_queue", None)
                            if audio_queue:
                                try:
                                    # Wait up to 0.5s for audio queue to drain
                                    drain_start = asyncio.get_running_loop().time()
                                    # Polling is intentional: the provider
                                    # owns this queue and join() would wait
                                    # past the deadline.
                                    while (  # noqa: ASYNC110
                                        not audio_queue.empty()
                                        and (asyncio.get_running_loop().time() - drain_start) < 0.5
                                    ):
                                        await asyncio.sleep(0.005)
                                    if audio_queue.empty():
                                        logger.debug("Soniox audio queue drained successfully")
                                    else:
                                        logger.warning(
                                            f"Soniox audio queue not fully drained (approx {audio_queue.qsize()} items remaining)"
                                        )
                                except Exception as e:
                                    logger.debug(f"Audio queue drain check error: {e}")

                            # Push-to-talk stop uses Soniox's explicit manual
                            # finalization contract first. The following empty
                            # message ends the stream after the finalize request;
                            # WebSocket ordering guarantees the provider sees
                            # both in this order.
                            final_generation_before_stop = self._final_transcription_generation
                            settled_before_stop = step.manual_finalize_results.settled
                            step.manual_stop_requested = True
                            logger.debug("Requesting manual finalization from Soniox")
                            await websocket.send(_SONIOX_MANUAL_FINALIZE_MESSAGE)
                            logger.debug("Sending stop_recording to Soniox")
                            await websocket.send("")

                            # Wait for receive task to complete (gets final tokens + finished=True)
                            receive_task = getattr(step, "_receive_task", None)
                            if receive_task and not receive_task.done():
                                final_timeout = self._soniox_realtime_stop_final_timeout_seconds()
                                wait_result = await self._wait_for_soniox_manual_finalize(
                                    step,
                                    receive_task,
                                    settled_before=settled_before_stop,
                                    timeout_seconds=final_timeout,
                                )
                                if wait_result in {"final", "receive_done"}:
                                    soniox_manual_stop_done = True
                                    logger.debug(
                                        f"Soniox realtime stop completed via {wait_result} before pipeline shutdown"
                                    )
                                elif wait_result == "timeout":
                                    ws_state = websocket.state if websocket else "no websocket"
                                    final_received = self._final_transcription_generation > final_generation_before_stop
                                    logger.warning(
                                        f"Soniox realtime stop wait timeout ({final_timeout:g}s) - "
                                        f"ws_state={ws_state}, audio_bytes_sent={audio_bytes_sent}, "
                                        f"final_received={final_received}"
                                    )
                                    if websocket and websocket.state is State.OPEN:
                                        logger.debug("Retrying stop_recording signal to Soniox")
                                        try:
                                            await websocket.send("")
                                        except Exception as retry_err:
                                            logger.debug(f"Soniox retry send error: {retry_err}")
                                    if final_received:
                                        soniox_manual_stop_done = True
                                elif wait_result == "cancelled":
                                    logger.debug("Soniox receive task was cancelled during stop")
                                else:
                                    logger.debug(
                                        f"Soniox receive task did not finish cleanly during stop: {wait_result}"
                                    )
                            else:
                                if receive_task and receive_task.done():
                                    wait_result = await self._wait_for_soniox_manual_finalize(
                                        step,
                                        receive_task,
                                        settled_before=settled_before_stop,
                                        timeout_seconds=0.25,
                                    )
                                    soniox_manual_stop_done = wait_result in {"final", "receive_done"}
                                    logger.debug("Soniox receive task was already done")
                                else:
                                    if self._final_transcription_received.is_set():
                                        soniox_manual_stop_done = True
                                        logger.debug("Soniox final transcription received without receive task")
                                    else:
                                        logger.warning("No Soniox receive task found")
                        elif websocket:
                            logger.warning(
                                f"Soniox websocket not open on stop (state={websocket.state}) - transcription may be incomplete"
                            )
                        else:
                            logger.warning("No Soniox websocket found - recording may have failed to connect")
                    except Exception as e:
                        logger.debug(f"Soniox stop handling error: {e}")

        # Now request pipeline shutdown
        # If we already did manual stop for Soniox RT, use cancel to skip pipecat's stop flow
        # which would try to send stop_recording again
        stop_future = None
        if self.task and not self.task.has_finished():
            if soniox_manual_stop_done:
                stop_future = asyncio.create_task(self.task.cancel(reason="manual stop completed"))
            else:
                stop_future = asyncio.create_task(self.task.stop_when_done())

        wait_timeout = timeout_secs
        if wait_timeout is None:
            # Modulate owns a bounded 30-second wait for its final ``done``
            # message. Give that provider error enough time to traverse the
            # downstream ErrorFrame lane before the outer pipeline watchdog
            # cancels the task; using the same 30-second deadline made the two
            # timeouts race and could misclassify a provider hang as an
            # internal pipeline failure. Other realtime providers retain the
            # existing 30-second budget.
            if is_async_finalization:
                wait_timeout = 600.0
            elif self.service_name in {"modulate", "meta_stt"}:
                wait_timeout = 40.0
            else:
                wait_timeout = 30.0

        try:
            # Wait for either start_done (pipeline completely finished) or timeout
            await asyncio.wait_for(self._start_done.wait(), timeout=wait_timeout)
        except TimeoutError:
            logger.warning(f"Timeout while stopping pipeline (>{wait_timeout}s); forcing cancel")
            self._record_terminal_error(f"Transcription did not finish within {wait_timeout:g} seconds.")
            await self._cancel_worker_past_end_frame(self.task, reason="stop timeout")
            if self.runner:
                try:
                    await self.runner.cancel()
                except Exception as e:
                    logger.debug(f"Runner cancel error: {e}")

        # Always retrieve the stop task result. A fast failure can complete
        # before _start_done is observed; skipping an already-done task leaves
        # its exception unconsumed and produces noisy asyncio warnings.
        if stop_future is not None:
            stop_result = (await asyncio.gather(stop_future, return_exceptions=True))[0]
            if isinstance(stop_result, BaseException) and not isinstance(
                stop_result,
                asyncio.CancelledError,
            ):
                logger.debug(f"Pipeline stop task warning: {stop_result}")

        # Flush any buffered transcription as a last resort.
        try:
            if hasattr(self, "text_injector") and self.text_injector:
                await self.text_injector.flush_async()
        except Exception as e:
            logger.debug(f"TextInjector flush warning: {e}")

        # Explicitly cleanup Soniox realtime service if present to clear dangling tasks.
        soniox_steps = []
        try:
            if self.pipeline and self.pipeline.steps:
                soniox_steps = [s for s in self.pipeline.steps if s.__class__.__name__ == "SonioxSTTService"]
        except Exception:
            soniox_steps = []
        for step in soniox_steps:
            try:
                if hasattr(step, "_cleanup"):
                    await step._cleanup()
                for attr in ("_keepalive_task", "_receive_task"):
                    t = getattr(step, attr, None)
                    if t:
                        t.cancel()
                        await asyncio.gather(t, return_exceptions=True)
            except Exception as e:
                logger.debug(f"Soniox cleanup warning: {e}")

        await self._cleanup_audio_input()
        self._break_pipeline_cycles()
        self.is_active = False
        if self.on_status_change:
            self.on_status_change("Error" if self._terminal_error else "Stopped")
        if self._terminal_error:
            raise RuntimeError(self._terminal_error)

    def _break_pipeline_cycles(self) -> None:
        """Release session resources without scanning the entire Python heap on the event loop."""
        pipeline = self.pipeline
        if pipeline is not None:
            steps = getattr(pipeline, "steps", None) or getattr(pipeline, "_processors", None) or ()
            for step in steps:
                with contextlib.suppress(Exception):
                    vad_analyzer = getattr(step, "_vad_analyzer", None)
                    executor = getattr(vad_analyzer, "_executor", None)
                    if executor is not None and callable(getattr(executor, "shutdown", None)):
                        executor.shutdown(wait=False)
                with contextlib.suppress(Exception):
                    step._prev = None
                    step._next = None
