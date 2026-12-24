"""Settings get/update, transcript summarization/cancel/delete/list/get, and microphone queries."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src import cohere_model as cohere
from src.api.transcript_routes import CancellationPersistenceUnavailable, SummaryOutcome, TranscriptRecovery
from src.audio_devices import normalize_device_name
from src.core.media_progress import MediaProgressSample
from src.core.provider_capabilities import get_capabilities
from src.core.provider_errors import provider_user_error
from src.core.ws_contracts import local_polishing_model_progress_event, summary_preview_event
from src.device_monitor import get_device_guard_lock
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.summary_html import preview_summary_html
from src.web_api_helpers import release_idle_cohere
from src.web_api_models import TranscriptRecord, _BackgroundCleanupOutcome

if TYPE_CHECKING:
    from src.web_api import TranscriptDeleteStatus


_SUMMARY_PREVIEW_INTERVAL_SECONDS = 0.4


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiSettingsTranscriptsMixin:
    """Settings get/update, transcript summarization/cancel/delete/list/get, and microphone queries."""

    async def settings_snapshot(self) -> dict[str, Any]:
        """Wait for admitted changes before reconciling a missing PUT response."""
        async with self._settings_update_lock:
            return await asyncio.to_thread(self.get_settings)

    def get_settings(self) -> dict[str, Any]:
        file_upload_limits = _wa()._build_file_upload_limits(_wa()._configured_file_upload_provider())

        return {
            "hotkey": _wa()._hotkey_to_display(_wa().Config.HOTKEY),
            "hotkeyRaw": _wa().Config.HOTKEY,
            "mode": _wa().Config.MODE,
            "defaultSttService": _wa().Config.DEFAULT_STT_SERVICE,
            "sonioxMode": _wa().Config.SONIOX_MODE,
            "sonioxRegion": _wa().Config.SONIOX_REGION,
            "sonioxRealtimeModel": _wa().Config.SONIOX_RT_MODEL,
            "sonioxAsyncModel": _wa().Config.SONIOX_ASYNC_MODEL,
            "transcriptionProviderModels": _wa().Config.transcription_provider_models(),
            "language": _wa().Config.LANGUAGE,
            "micDevice": _wa().Config.MIC_DEVICE or "default",
            "favoriteMic": _wa().Config.FAVORITE_MIC or "",
            "micAlwaysOn": bool(_wa().Config.MIC_ALWAYS_ON),
            "micAutoStopEnabled": bool(_wa().Config.MIC_AUTO_STOP_ENABLED),
            "micAutoStopSilenceSeconds": _wa().Config.MIC_AUTO_STOP_SILENCE_SECONDS,
            "segmentSpeechWithVad": bool(getattr(_wa().Config, "SEGMENT_SPEECH_WITH_VAD", False)),
            "debug": bool(_wa().Config.DEBUG),
            "customVocab": _wa().Config.CUSTOM_VOCAB or "",
            "summarizationPrompt": _wa().Config.SUMMARIZATION_PROMPT or "",
            "summarizationModel": _wa().Config.SUMMARIZATION_MODEL or _wa().Config.DEFAULT_SUMMARIZATION_MODEL,
            "autoSummarize": bool(_wa().Config.AUTO_SUMMARIZE),
            "youtubePreferCaptions": bool(_wa().Config.YOUTUBE_PREFER_CAPTIONS),
            "voiceprintLibraryOptIn": bool(_wa().Config.VOICEPRINT_LIBRARY_OPT_IN),
            "postProcessingEnabled": bool(_wa().Config.POST_PROCESSING_ENABLED),
            "postProcessingEngine": _wa().Config.POST_PROCESSING_ENGINE,
            "localPolishingVariant": _wa().Config.LOCAL_POLISHING_VARIANT,
            "postProcessingHotkey": _wa()._hotkey_to_display(_wa().Config.POST_PROCESSING_HOTKEY),
            "postProcessingHotkeyRaw": _wa().Config.POST_PROCESSING_HOTKEY,
            "meetingHotkey": _wa()._hotkey_to_display(_wa().Config.MEETING_HOTKEY),
            "meetingHotkeyRaw": _wa().Config.MEETING_HOTKEY,
            "remoteDesktopHotkeys": _wa().Config.REMOTE_DESKTOP_HOTKEYS,
            "meetingTranscriptionMode": _wa().Config.MEETING_TRANSCRIPTION_MODE,
            "meetingFinalProvider": _wa().Config.MEETING_FINAL_PROVIDER,
            "meetingAnalysisModel": _wa().Config.MEETING_ANALYSIS_MODEL,
            "meetingSmartTurnEnabled": bool(_wa().Config.MEETING_SMART_TURN_ENABLED),
            "meetingAutoAnalyze": bool(_wa().Config.MEETING_AUTO_ANALYZE),
            "meetingAecEnabled": bool(_wa().Config.MEETING_AEC_ENABLED),
            "meetingAudioRetentionDays": int(_wa().Config.MEETING_AUDIO_RETENTION_DAYS),
            "speakerDiarizationFallbackEnabled": bool(_wa().Config.SPEAKER_DIARIZATION_FALLBACK_ENABLED),
            "postProcessingPrompt": _wa().Config.POST_PROCESSING_PROMPT or _wa().Config._DEFAULT_POST_PROCESSING_PROMPT,
            "postProcessingModel": _wa().Config.POST_PROCESSING_MODEL or _wa().Config.DEFAULT_POST_PROCESSING_MODEL,
            "postProcessingFallbackModel": (
                _wa().Config.POST_PROCESSING_FALLBACK_MODEL or _wa().Config.DEFAULT_POST_PROCESSING_FALLBACK_MODEL
            ),
            "openaiSttModel": _wa().Config.OPENAI_STT_MODEL,
            "openaiRealtimeSttModel": _wa().Config.OPENAI_REALTIME_STT_MODEL,
            "onnxModel": _wa().Config.ONNX_MODEL,
            "onnxQuantization": _wa().Config.ONNX_QUANTIZATION,
            "onnxUseGpu": bool(_wa().Config.ONNX_USE_GPU),
            "visualizerBarCount": _wa().Config.VISUALIZER_BAR_COUNT,
            "overlayVisualizerStyle": _wa().Config.OVERLAY_VISUALIZER_STYLE,
            "diagnosticLoggingEnabled": bool(_wa().Config.DIAGNOSTIC_LOGGING_ENABLED),
            "fileUploadLimits": file_upload_limits,
            "apiKeys": {
                "soniox": _wa().Config.SONIOX_API_KEY or "",
                "mistral": getattr(_wa().Config, "MISTRAL_API_KEY", "") or "",
                "smallest": getattr(_wa().Config, "SMALLEST_API_KEY", "") or "",
                "assemblyai": _wa().Config.ASSEMBLYAI_API_KEY or "",
                "deepgram": _wa().Config.DEEPGRAM_API_KEY or "",
                "openai": _wa().Config.OPENAI_API_KEY or "",
                "openrouter": getattr(_wa().Config, "OPENROUTER_API_KEY", "") or "",
                "meta": getattr(_wa().Config, "MODEL_API_KEY", "") or "",
                "cerebras": getattr(_wa().Config, "CEREBRAS_API_KEY", "") or "",
                "celeris": getattr(_wa().Config, "CELERIS_API_KEY", "") or "",
                "azureMaiSpeechKey": getattr(_wa().Config, "AZURE_MAI_SPEECH_KEY", "") or "",
                "azureMaiRegion": getattr(_wa().Config, "AZURE_MAI_REGION", "") or "northeurope",
                "azureMaiModel": _wa().Config.AZURE_MAI_MODEL or _wa().Config.DEFAULT_AZURE_MAI_MODEL,
                "gladia": _wa().Config.GLADIA_API_KEY or "",
                "groq": _wa().Config.GROQ_API_KEY or "",
                "speechmatics": _wa().Config.SPEECHMATICS_API_KEY or "",
                "modulate": getattr(_wa().Config, "MODULATE_API_KEY", "") or "",
                "elevenlabs": _wa().Config.ELEVENLABS_API_KEY or "",
                "googleApiKey": getattr(_wa().Config, "GOOGLE_API_KEY", "") or "",
                "googleApplicationCredentials": _wa().Config.GOOGLE_APPLICATION_CREDENTIALS or "",
                "youtubeApiKey": getattr(_wa().Config, "YOUTUBE_API_KEY", "") or "",
            },
        }

    async def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with self._settings_update_lock:
            return await self._update_settings_unlocked(payload)

    async def _update_settings_unlocked(self, payload: dict[str, Any]) -> dict[str, Any]:
        _wa()._validate_settings_text_lengths(payload)
        diagnostic_logging_enabled = payload.get("diagnosticLoggingEnabled")
        if "diagnosticLoggingEnabled" in payload and not isinstance(diagnostic_logging_enabled, bool):
            raise ValueError("Diagnostic logging must be a boolean.")
        old_hotkey = _wa().Config.HOTKEY
        old_post_processing_hotkey = _wa().Config.POST_PROCESSING_HOTKEY
        old_meeting_hotkey = _wa().Config.MEETING_HOTKEY
        old_mode = _wa().Config.MODE
        previous_stt = (_wa().Config.DEFAULT_STT_SERVICE, _wa().Config.ONNX_MODEL)
        old_mic_device = str(getattr(_wa().Config, "MIC_DEVICE", "default") or "default")
        old_favorite_mic = str(getattr(_wa().Config, "FAVORITE_MIC", "") or "")
        if "remoteDesktopHotkeys" in payload and not isinstance(payload["remoteDesktopHotkeys"], bool):
            raise ValueError("Remote desktop hotkeys must be a boolean.")
        validated_mode: str | None = None
        validated_service: str | None = None
        validated_soniox_mode: str | None = None
        validated_soniox_region: str | None = None
        validated_summarization_model: str | None = None
        validated_meeting_analysis_model: str | None = None
        validated_meeting_transcription_mode: str | None = None
        validated_meeting_final_provider: str | None = None
        validated_onnx_model: str | None = None
        validated_onnx_quantization: str | None = None
        validated_overlay_visualizer_style: str | None = None
        validated_post_processing_engine: str | None = None
        validated_post_processing_fallback_model: str | None = None
        validated_local_polishing_variant: str | None = None
        mic_runtime_changed = False
        mic_route_changed = False

        # Validate first to avoid partial updates on invalid payloads.
        if "micAutoStopEnabled" in payload and type(payload["micAutoStopEnabled"]) is not bool:
            raise ValueError("Automatic microphone stop must be a boolean.")
        if "micAutoStopSilenceSeconds" in payload:
            silence_seconds = payload["micAutoStopSilenceSeconds"]
            if type(silence_seconds) is not int or not 1 <= silence_seconds <= 10:
                raise ValueError("Microphone silence timeout must be an integer from 1 to 10 seconds.")
        if "mode" in payload and isinstance(payload["mode"], str):
            validated_mode = _wa()._validate_mode(payload["mode"])
        if "defaultSttService" in payload and isinstance(payload["defaultSttService"], str):
            validated_service = _wa()._validate_default_stt_service(payload["defaultSttService"])
        if "sonioxMode" in payload and isinstance(payload["sonioxMode"], str):
            validated_soniox_mode = _wa()._validate_soniox_mode(payload["sonioxMode"])
        if "sonioxRegion" in payload:
            if not isinstance(payload["sonioxRegion"], str):
                raise ValueError("Soniox region must be text.")
            validated_soniox_region = _wa()._validate_soniox_region(payload["sonioxRegion"])
        if "summarizationModel" in payload and isinstance(payload["summarizationModel"], str):
            validated_summarization_model = _wa()._validate_summarization_model(payload["summarizationModel"])
        if "meetingAnalysisModel" in payload and isinstance(payload["meetingAnalysisModel"], str):
            validated_meeting_analysis_model = _wa()._validate_summarization_model(payload["meetingAnalysisModel"])
        if "meetingTranscriptionMode" in payload:
            if not isinstance(payload["meetingTranscriptionMode"], str):
                raise ValueError("Meeting transcription mode must be text.")
            candidate_mode = payload["meetingTranscriptionMode"].strip().lower()
            if candidate_mode not in _wa()._MEETING_TRANSCRIPTION_MODES:
                raise ValueError("Unsupported meeting transcription mode.")
            validated_meeting_transcription_mode = candidate_mode
        if "meetingFinalProvider" in payload and isinstance(payload["meetingFinalProvider"], str):
            candidate = payload["meetingFinalProvider"].strip().lower()
            if candidate not in _wa()._MEETING_FINAL_STT_PROVIDERS:
                raise ValueError("Unsupported final meeting transcription provider.")
            validated_meeting_final_provider = candidate
        validated_post_processing_model: str | None = None
        if "postProcessingModel" in payload and isinstance(payload["postProcessingModel"], str):
            validated_post_processing_model = _wa()._validate_summarization_model(payload["postProcessingModel"])
        if "postProcessingFallbackModel" in payload:
            if not isinstance(payload["postProcessingFallbackModel"], str):
                raise ValueError("Post-processing fallback model must be text.")
            validated_post_processing_fallback_model = _wa()._validate_post_processing_fallback_model(
                payload["postProcessingFallbackModel"]
            )
        if "postProcessingEngine" in payload:
            if not isinstance(payload["postProcessingEngine"], str):
                raise ValueError("Post-processing engine must be text.")
            candidate_engine = payload["postProcessingEngine"].strip().lower()
            if candidate_engine not in {"cloud", "local"}:
                raise ValueError("Unsupported post-processing engine.")
            validated_post_processing_engine = candidate_engine
        if "localPolishingVariant" in payload:
            if not isinstance(payload["localPolishingVariant"], str):
                raise ValueError("Local polishing variant must be text.")
            candidate_variant = payload["localPolishingVariant"].strip().lower()
            if candidate_variant != "qad_q4_0":
                raise ValueError("Unsupported local polishing variant.")
            validated_local_polishing_variant = candidate_variant
        has_onnx_model = "onnxModel" in payload and isinstance(payload["onnxModel"], str)
        has_onnx_quantization = "onnxQuantization" in payload and isinstance(
            payload["onnxQuantization"],
            str,
        )
        if has_onnx_model or has_onnx_quantization:
            requested_model = payload["onnxModel"].strip() if has_onnx_model else _wa().Config.ONNX_MODEL
            preferred = cohere.default_quantization(requested_model, _wa().Config.ONNX_QUANTIZATION)
            selected_model, selected_quantization = _wa()._validate_onnx_selection(
                requested_model,
                payload["onnxQuantization"] if has_onnx_quantization else preferred,
            )
            if has_onnx_model:
                validated_onnx_model = selected_model
            if has_onnx_quantization or selected_quantization != _wa().Config.ONNX_QUANTIZATION:
                validated_onnx_quantization = selected_quantization
        if validated_service is not None:
            _wa()._validate_local_provider_ready(validated_service, model=validated_onnx_model)
        if "overlayVisualizerStyle" in payload:
            if not isinstance(payload["overlayVisualizerStyle"], str):
                raise ValueError("Overlay visualizer style must be a string.")
            candidate_overlay_visualizer_style = payload["overlayVisualizerStyle"].strip().lower()
            if candidate_overlay_visualizer_style not in _wa().Config.OVERLAY_VISUALIZER_STYLES:
                raise ValueError("Unsupported overlay visualizer style.")
            validated_overlay_visualizer_style = candidate_overlay_visualizer_style

        local_selection_touched = (
            validated_post_processing_engine is not None or validated_local_polishing_variant is not None
        )
        effective_post_processing_engine = (
            (validated_post_processing_engine or str(_wa().Config.POST_PROCESSING_ENGINE)).strip().lower()
        )
        effective_local_polishing_variant = (
            (validated_local_polishing_variant or str(_wa().Config.LOCAL_POLISHING_VARIANT)).strip().lower()
        )
        if local_selection_touched and (
            effective_post_processing_engine == "local" or validated_local_polishing_variant is not None
        ):
            selected_local_model = self._local_polishing_model_snapshot(effective_local_polishing_variant)
            if not selected_local_model or not selected_local_model.get("installed"):
                raise ValueError("Install the selected local polishing model before using it.")
            if selected_local_model.get("status") != "ready":
                raise ValueError("The selected local polishing model is not ready yet.")
            if effective_post_processing_engine == "local" and not selected_local_model.get("runtimeReady"):
                await self._cancel_local_polishing_prewarms()
                if not await self._local_polisher.prewarm(effective_local_polishing_variant):
                    failed_model = self._local_polishing_model_snapshot(effective_local_polishing_variant)
                    if failed_model is not None:
                        await self._broadcast_local_polishing_model(effective_local_polishing_variant)
                    raise ValueError(
                        "The verified local polishing runtime could not start. Reinstall Scriber or use cloud cleanup."
                    )
        if validated_post_processing_engine == "cloud":
            await self._cancel_local_polishing_prewarms()
            await self._local_polisher.unload()

        if "hotkey" in payload and isinstance(payload["hotkey"], str):
            normalized = _wa()._normalize_hotkey_for_backend(payload["hotkey"])
            if normalized:
                _wa().Config.set_hotkey(normalized)

        if "postProcessingHotkey" in payload and isinstance(payload["postProcessingHotkey"], str):
            normalized = _wa()._normalize_hotkey_for_backend(payload["postProcessingHotkey"])
            if normalized:
                _wa().Config.set_post_processing_hotkey(normalized)

        if "meetingHotkey" in payload and isinstance(payload["meetingHotkey"], str):
            normalized = _wa()._normalize_hotkey_for_backend(payload["meetingHotkey"])
            if normalized:
                _wa().Config.set_meeting_hotkey(normalized)

        if validated_mode is not None:
            _wa().Config.set_mode(validated_mode)

        if "remoteDesktopHotkeys" in payload:
            _wa().Config.set_remote_desktop_hotkeys(payload["remoteDesktopHotkeys"])

        if validated_service is not None:
            _wa().Config.set_default_service(validated_service)

        if validated_soniox_mode is not None:
            _wa().Config.set_soniox_mode(validated_soniox_mode)

        if validated_service is not None or validated_soniox_mode is not None:
            selected_service = str(_wa().Config.DEFAULT_STT_SERVICE or "").strip().lower()
            selected_is_native_realtime = bool(
                get_capabilities(selected_service).supports_live_streaming
                and not (selected_service == "soniox" and _wa().Config.SONIOX_MODE == "async")
            )
            if selected_is_native_realtime:
                # A warm analyzer can remain from a previously selected
                # segmented route. Drop that unused model as soon as Settings
                # moves to a native provider; the runtime also refuses to
                # attach or replenish Silero for the session itself.
                _wa().discard_vad_cache_without_importing_pipeline()

        if validated_soniox_region is not None:
            _wa().Config.set_soniox_region(validated_soniox_region)

        if "sonioxAsyncModel" in payload and isinstance(payload["sonioxAsyncModel"], str):
            _wa().Config.SONIOX_ASYNC_MODEL = payload["sonioxAsyncModel"].strip()
            _wa().os.environ["SCRIBER_SONIOX_ASYNC_MODEL"] = _wa().Config.SONIOX_ASYNC_MODEL

        if "language" in payload and isinstance(payload["language"], str):
            _wa().Config.set_language(payload["language"])

        if "micDevice" in payload and isinstance(payload["micDevice"], str):
            _wa().Config.set_mic_device(payload["micDevice"])
            _wa().invalidate_mic_device_resolution_cache()
            mic_runtime_changed = True
            mic_route_changed = str(getattr(_wa().Config, "MIC_DEVICE", "default") or "default") != old_mic_device

        if "favoriteMic" in payload and isinstance(payload["favoriteMic"], str):
            _wa().Config.set_favorite_mic(payload["favoriteMic"])
            _wa().invalidate_mic_device_resolution_cache()
            mic_runtime_changed = True
            mic_route_changed = mic_route_changed or (
                str(getattr(_wa().Config, "FAVORITE_MIC", "") or "") != old_favorite_mic
            )

        if "micAutoStopEnabled" in payload:
            _wa().Config.set_mic_auto_stop_enabled(payload["micAutoStopEnabled"])
        if "micAutoStopSilenceSeconds" in payload:
            _wa().Config.set_mic_auto_stop_silence_seconds(payload["micAutoStopSilenceSeconds"])
        mic_always_on = _wa()._payload_bool(payload, "micAlwaysOn")
        if mic_always_on is not None:
            _wa().Config.set_mic_always_on(mic_always_on)
            mic_runtime_changed = True

        segment_speech_with_vad = _wa()._payload_bool(payload, "segmentSpeechWithVad")
        if segment_speech_with_vad is not None:
            _wa().Config.set_segment_speech_with_vad(segment_speech_with_vad)
            if not segment_speech_with_vad:
                # Release an unused startup warmup without making a Settings
                # mutation import the complete Pipecat pipeline.  Cleanup is
                # deliberately best-effort and cannot roll back the setting.
                _wa().discard_vad_cache_without_importing_pipeline()

        debug_enabled = _wa()._payload_bool(payload, "debug")
        if debug_enabled is not None:
            _wa().Config.set_debug(debug_enabled)

        if "customVocab" in payload and isinstance(payload["customVocab"], str):
            _wa().Config.CUSTOM_VOCAB = payload["customVocab"].strip()
            _wa().os.environ["SCRIBER_CUSTOM_VOCAB"] = _wa().Config.CUSTOM_VOCAB

        if "summarizationPrompt" in payload and isinstance(payload["summarizationPrompt"], str):
            _wa().Config.set_summarization_prompt(payload["summarizationPrompt"])

        if validated_summarization_model is not None:
            _wa().Config.set_summarization_model(validated_summarization_model)

        if validated_meeting_analysis_model is not None:
            _wa().Config.set_meeting_analysis_model(validated_meeting_analysis_model)

        if validated_meeting_transcription_mode is not None:
            _wa().Config.set_meeting_transcription_mode(validated_meeting_transcription_mode)

        if validated_meeting_final_provider is not None:
            _wa().Config.set_meeting_final_provider(validated_meeting_final_provider)

        meeting_smart_turn = _wa()._payload_bool(payload, "meetingSmartTurnEnabled")
        if meeting_smart_turn is not None:
            _wa().Config.set_meeting_smart_turn_enabled(meeting_smart_turn)

        meeting_auto_analyze = _wa()._payload_bool(payload, "meetingAutoAnalyze")
        if meeting_auto_analyze is not None:
            _wa().Config.set_meeting_auto_analyze(meeting_auto_analyze)

        meeting_aec = _wa()._payload_bool(payload, "meetingAecEnabled")
        if meeting_aec is not None:
            _wa().Config.set_meeting_aec_enabled(meeting_aec)

        if "meetingAudioRetentionDays" in payload:
            try:
                _wa().Config.set_meeting_audio_retention_days(int(payload["meetingAudioRetentionDays"]))
            except (TypeError, ValueError) as exc:
                raise ValueError("Meeting audio retention must be a whole number of days.") from exc

        diarization_fallback = _wa()._payload_bool(payload, "speakerDiarizationFallbackEnabled")
        if diarization_fallback is not None:
            _wa().Config.set_speaker_diarization_fallback_enabled(diarization_fallback)

        if validated_post_processing_model is not None:
            _wa().Config.set_post_processing_model(validated_post_processing_model)

        if validated_post_processing_fallback_model is not None:
            _wa().Config.set_post_processing_fallback_model(validated_post_processing_fallback_model)

        if validated_local_polishing_variant is not None:
            _wa().Config.set_local_polishing_variant(validated_local_polishing_variant)

        if validated_post_processing_engine is not None:
            _wa().Config.set_post_processing_engine(validated_post_processing_engine)

        if local_selection_touched:
            selected_local_model = self._local_polishing_model_snapshot(effective_local_polishing_variant)
            if selected_local_model is not None:
                self._enqueue_control_broadcast(local_polishing_model_progress_event(selected_local_model))

        auto_summarize = _wa()._payload_bool(payload, "autoSummarize")
        if auto_summarize is not None:
            _wa().Config.AUTO_SUMMARIZE = auto_summarize
            _wa().os.environ["SCRIBER_AUTO_SUMMARIZE"] = "1" if _wa().Config.AUTO_SUMMARIZE else "0"

        youtube_prefer_captions = _wa()._payload_bool(payload, "youtubePreferCaptions")
        if youtube_prefer_captions is not None:
            _wa().Config.set_youtube_prefer_captions(youtube_prefer_captions)

        voiceprint_opt_in = _wa()._payload_bool(payload, "voiceprintLibraryOptIn")
        if voiceprint_opt_in is not None:
            await asyncio.to_thread(
                self._meeting_store.set_speaker_library_enabled,
                voiceprint_opt_in,
            )
            _wa().Config.set_voiceprint_library_opt_in(voiceprint_opt_in)

        post_processing_enabled = _wa()._payload_bool(payload, "postProcessingEnabled")
        if post_processing_enabled is not None:
            _wa().Config.set_post_processing_enabled(post_processing_enabled)

        if "postProcessingPrompt" in payload and isinstance(payload["postProcessingPrompt"], str):
            _wa().Config.set_post_processing_prompt(payload["postProcessingPrompt"])

        if "openaiSttModel" in payload and isinstance(payload["openaiSttModel"], str):
            _wa().Config.set_openai_stt_model(payload["openaiSttModel"])

        if "openaiRealtimeSttModel" in payload and isinstance(payload["openaiRealtimeSttModel"], str):
            _wa().Config.set_openai_realtime_stt_model(payload["openaiRealtimeSttModel"])

        if validated_onnx_model is not None:
            _wa().Config.set_onnx_model(validated_onnx_model)

        if validated_onnx_quantization is not None:
            _wa().Config.set_onnx_quantization(validated_onnx_quantization)

        onnx_use_gpu = _wa()._payload_bool(payload, "onnxUseGpu")
        if onnx_use_gpu is not None:
            _wa().Config.set_onnx_use_gpu(onnx_use_gpu)

        visualizer_settings_changed = False
        if "visualizerBarCount" in payload:
            try:
                count = int(payload["visualizerBarCount"])
                _wa().Config.set_visualizer_bar_count(count)
                visualizer_settings_changed = True
            except ValueError, TypeError:
                pass

        if validated_overlay_visualizer_style is not None:
            _wa().Config.set_overlay_visualizer_style(validated_overlay_visualizer_style)
            visualizer_settings_changed = True

        if visualizer_settings_changed:
            from src.native_overlay import sync_overlay_visualizer_settings

            try:
                await to_thread_cancellation_barrier(sync_overlay_visualizer_settings)
            except Exception as sync_err:
                _wa().logger.debug("Native overlay visualizer settings sync failed: {}", sync_err)

        if diagnostic_logging_enabled is not None:
            from src.runtime.diagnostic_preferences import apply_diagnostic_logging_preference

            await to_thread_cancellation_barrier(apply_diagnostic_logging_preference, diagnostic_logging_enabled)

        api_keys = payload.get("apiKeys")
        if isinstance(api_keys, dict):
            for key in (
                "soniox",
                "mistral",
                "smallest",
                "assemblyai",
                "deepgram",
                "openai",
                "openrouter",
                "meta",
                "cerebras",
                "celeris",
                "gladia",
                "groq",
                "speechmatics",
                "modulate",
                "elevenlabs",
            ):
                if key in api_keys and isinstance(api_keys[key], str):
                    _wa().Config.set_api_key(key, api_keys[key])

            if "azureMaiSpeechKey" in api_keys and isinstance(api_keys["azureMaiSpeechKey"], str):
                _wa().Config.AZURE_MAI_SPEECH_KEY = api_keys["azureMaiSpeechKey"].strip()
                _wa().os.environ["AZURE_MAI_SPEECH_KEY"] = _wa().Config.AZURE_MAI_SPEECH_KEY
            if "azureMaiRegion" in api_keys and isinstance(api_keys["azureMaiRegion"], str):
                _wa().Config.AZURE_MAI_REGION = api_keys["azureMaiRegion"].strip() or "northeurope"
                _wa().os.environ["SCRIBER_AZURE_MAI_REGION"] = _wa().Config.AZURE_MAI_REGION
            if "azureMaiModel" in api_keys and isinstance(api_keys["azureMaiModel"], str):
                _wa().Config.AZURE_MAI_MODEL = api_keys["azureMaiModel"].strip() or _wa().Config.DEFAULT_AZURE_MAI_MODEL
                _wa().os.environ["SCRIBER_AZURE_MAI_MODEL"] = _wa().Config.AZURE_MAI_MODEL

            if "googleApiKey" in api_keys and isinstance(api_keys["googleApiKey"], str):
                _wa().Config.GOOGLE_API_KEY = api_keys["googleApiKey"].strip()
                _wa().os.environ["GOOGLE_API_KEY"] = _wa().Config.GOOGLE_API_KEY
            if "googleApplicationCredentials" in api_keys and isinstance(api_keys["googleApplicationCredentials"], str):
                _wa().Config.GOOGLE_APPLICATION_CREDENTIALS = api_keys["googleApplicationCredentials"].strip()
                _wa().os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _wa().Config.GOOGLE_APPLICATION_CREDENTIALS

            if "youtubeApiKey" in api_keys and isinstance(api_keys["youtubeApiKey"], str):
                _wa().Config.YOUTUBE_API_KEY = api_keys["youtubeApiKey"].strip()
                _wa().os.environ["YOUTUBE_API_KEY"] = _wa().Config.YOUTUBE_API_KEY

        if (
            old_hotkey != _wa().Config.HOTKEY
            or old_post_processing_hotkey != _wa().Config.POST_PROCESSING_HOTKEY
            or old_meeting_hotkey != _wa().Config.MEETING_HOTKEY
            or old_mode != _wa().Config.MODE
        ):
            self.register_hotkeys()

        if previous_stt == ("onnx_local", cohere.MODEL_ID) and previous_stt != (
            _wa().Config.DEFAULT_STT_SERVICE,
            _wa().Config.ONNX_MODEL,
        ):
            release_idle_cohere()

        if mic_runtime_changed:
            await self._sync_idle_mic_prewarm_after_settings(
                force_route_restart=mic_route_changed,
            )

        await self.broadcast({"type": "settings_updated"})
        # update_settings already holds the snapshot lock.
        settings = await asyncio.to_thread(self.get_settings)
        # Start the quiet period only after the update response snapshot is
        # ready. Slow device/config reads must not consume the debounce window
        # and allow a disk write to race the next sequential settings change.
        self._schedule_settings_persist()
        return settings

    def _summary_preview_publisher(self, transcript_id: str) -> Callable[[str], None]:
        """Show a growing summary in open windows a few times per second.

        An empty text takes a rejected answer back at once.
        """
        next_at = 0.0
        shown = False
        # Whatever an earlier generation of this transcript still has in the queue is obsolete.
        self._discard_summary_preview(transcript_id)

        def publish(text: str) -> None:
            nonlocal next_at, shown
            if not text:
                next_at = 0.0
                if shown:
                    shown = False
                    self._enqueue_control_broadcast(summary_preview_event(transcript_id, ""))
                return
            now = _wa().time.monotonic()
            if now < next_at or not getattr(self, "_client_count", 0):
                return
            next_at = now + _SUMMARY_PREVIEW_INTERVAL_SECONDS
            try:
                html = preview_summary_html(text)
                if html:
                    shown = True
                    self._enqueue_control_broadcast(summary_preview_event(transcript_id, html))
            except Exception as exc:
                # The generation goes on and is checked when it is complete.
                _wa().logger.debug("Skipping summary preview: {}", type(exc).__name__)

        return publish

    async def _begin_record_summary(self, record: TranscriptRecord) -> None:
        record.mark_summary_pending()
        await self._save_transcript_summary_state_async(record, require_success=True)
        await self._broadcast_history_updated(record=record, reason="summary_pending")

    async def _complete_record_summary(self, record: TranscriptRecord, summary: str) -> None:
        record.mark_summary_completed(summary)
        await self._save_transcript_summary_state_async(record, include_summary=True, require_success=True)
        await self._broadcast_history_updated(record=record, reason="summary_completed")

    async def _fail_record_summary(
        self, record: TranscriptRecord, error: Exception | str, *, canceled: bool = False
    ) -> None:
        record.mark_summary_failed(error)
        await self._save_transcript_summary_state_async(record)
        await self._broadcast_history_updated(
            record=record, reason="summary_canceled" if canceled else "summary_failed"
        )

    async def summarize_transcript(self, transcript_id: str) -> SummaryOutcome:
        """Run one summary for a transcript and persist every state it passes.

        The whole lifecycle lives here rather than in the route module because
        it owns transcript state: the single-flight registration, the pending /
        completed / failed transitions, their durable writes, and the history
        broadcast that follows each one. A route only maps the outcome onto a
        response.

        Both storage paths are covered: a live history record, and a durable
        row whose in-memory record has already been evicted.
        """

        from src.summarization import summarize_text, summary_preview

        # A concurrent request can finish a paid generation while this one
        # is still loading an evicted transcript. Reserve the read first.
        # Auto-summary retains priority while File/YouTube are completing.
        if self._summary_running(transcript_id):
            return SummaryOutcome(kind="already_running")
        self._summary_reads.add(transcript_id)
        try:
            view = await self.transcript_view(transcript_id)
        finally:
            self._summary_reads.discard(transcript_id)
        record = self._get_history_record(transcript_id)
        if view is None or self.transcript_was_deleted(transcript_id):
            return SummaryOutcome(kind="not_found")

        if not view.content.strip():
            return SummaryOutcome(kind="empty_content")
        if view.status != "completed":
            return SummaryOutcome(kind="not_completed")

        summary_task = asyncio.current_task()
        # The finally below releases this call. A persistent podcast worker
        # must not accumulate one done callback for every processed episode.
        if summary_task is None or not self._register_summary_task(
            transcript_id, summary_task, unregister_on_done=False
        ):
            return SummaryOutcome(kind="already_running")

        async def persist_detached_failure(error: str, *, reason: str = "summary_failed") -> None:
            try:
                updated = await asyncio.to_thread(
                    _wa().db.update_transcript_summary_state,
                    transcript_id,
                    status="failed",
                    error=error,
                )
                if updated:
                    await self._broadcast_history_updated(reason=reason)
            except Exception as persist_error:
                _wa().logger.error(
                    "Failed to persist summary failure state for {}: {}",
                    transcript_id,
                    persist_error,
                )

        async def mark_failed(public_message: str | ValueError) -> None:
            if record is not None:
                await self._fail_record_summary(record, public_message)
            else:
                await persist_detached_failure(str(public_message))

        try:
            if record is not None:
                await self._begin_record_summary(record)
            else:
                updated = await asyncio.to_thread(
                    _wa().db.update_transcript_summary_state,
                    transcript_id,
                    status="pending",
                )
                if not updated:
                    return SummaryOutcome(kind="not_found")
                await self._broadcast_history_updated(reason="summary_pending")

            model = getattr(_wa().Config, "SUMMARIZATION_MODEL", "") or _wa().Config.DEFAULT_SUMMARIZATION_MODEL
            with summary_preview(self._summary_preview_publisher(transcript_id)):
                summary = await summarize_text(view.content, model, duration=view.duration)
            if self.transcript_was_deleted(transcript_id):
                return SummaryOutcome(
                    kind="not_found",
                    message="Transcript was deleted while summarization was running",
                )

            if record is not None:
                await self._complete_record_summary(record, summary)
                _wa().logger.info(f"Summarized transcript: {record.title} ({len(summary)} chars)")
            else:
                updated = await asyncio.to_thread(_wa().db.update_transcript_summary, transcript_id, summary)
                if not updated:
                    return SummaryOutcome(kind="not_found")
                await self._broadcast_history_updated(reason="summary_completed")
                _wa().logger.info(f"Summarized transcript: {transcript_id} ({len(summary)} chars)")
            return SummaryOutcome(kind="completed", summary=summary)
        except asyncio.CancelledError:
            if record is not None:
                await self._fail_record_summary(record, "Summary canceled", canceled=True)
            else:
                await persist_detached_failure("Summary canceled", reason="summary_canceled")
            raise
        except ValueError as exc:
            await mark_failed(exc)
            return SummaryOutcome(kind="rejected", message=str(exc))
        except Exception as exc:
            info = provider_user_error(None, exc)
            public_message = "Could not create the summary. Please try again."
            _wa().logger.error(
                "Summarization failed (error_type={}, code={})",
                type(exc).__name__,
                info.code or "unknown",
            )
            await mark_failed(public_message)
            return SummaryOutcome(kind="failed", message=public_message)
        finally:
            # The caller may be a persistent podcast worker. Ownership ends
            # with this summary call, even when its asyncio task keeps running.
            self._unregister_summary_task(transcript_id, summary_task)

    async def cancel_transcript(self, transcript_id: str) -> bool:
        """Cancel a running transcription task."""
        # Find record in history
        rec = self._get_history_record(transcript_id)

        if transcript_id in self._running_tasks:
            task = self._running_tasks[transcript_id]
            task.cancel()

            async def settle_registered_cancel() -> bool:
                current = self._get_history_record(transcript_id)
                if current and current.status == "processing":
                    current.step = "Stopping..."
                    current.updated_at = _wa().datetime.now().isoformat()
                    await self._broadcast_history_updated(record=current, reason="cancel_requested")
                task_results = await asyncio.gather(task, return_exceptions=True)
                for task_result in task_results:
                    if isinstance(task_result, CancellationPersistenceUnavailable):
                        raise task_result
                async with self._resume_jobs_lock:
                    current = self._get_history_record(transcript_id)
                    if current and current.status == "processing":
                        await self._finalize_canceled_background_job(current)
                return True

            canceled, pending_cancel = await await_with_delayed_cancellation(settle_registered_cancel())
            if pending_cancel is not None:
                raise pending_cancel
            return canceled

        # Also check if it's stuck in processing but no task running (e.g. restart)
        if rec and rec.status == "processing":
            self._background_job_cancel_requests.add(transcript_id)

            async def settle_cancel_request() -> bool:
                async with self._resume_jobs_lock:
                    current = self._get_history_record(transcript_id)
                    task = self._running_tasks.get(transcript_id)
                    if task is not None and not task.done():
                        task.cancel()
                        if current and current.status == "processing":
                            current.step = "Stopping..."
                            current.updated_at = _wa().datetime.now().isoformat()
                            await self._broadcast_history_updated(record=current, reason="cancel_requested")
                        task_results = await asyncio.gather(task, return_exceptions=True)
                        for task_result in task_results:
                            if isinstance(task_result, CancellationPersistenceUnavailable):
                                raise task_result
                        current = self._get_history_record(transcript_id)
                        if current and current.status == "processing":
                            await self._finalize_canceled_background_job(current)
                        return True
                    if current and current.status == "processing":
                        await self._finalize_canceled_background_job(current)
                        return True
                    return False

            try:
                canceled, pending_cancel = await await_with_delayed_cancellation(settle_cancel_request())
            finally:
                self._background_job_cancel_requests.discard(transcript_id)
            if pending_cancel is not None:
                raise pending_cancel
            return canceled

        return False

    async def delete_transcript_record(
        self,
        transcript_id: str,
        *,
        cancellation_timeout_seconds: float = 5.0,
    ) -> tuple[TranscriptDeleteStatus, TranscriptRecord | None]:
        """Persist deletion intent, then remove job, source, parent, and memory."""
        rec = self._get_history_record(transcript_id)
        if rec is None:
            persisted = await asyncio.to_thread(_wa().db.get_transcript, transcript_id)
            if persisted is None:
                return "not_found", None
            rec = self._record_from_persisted_data(persisted)

        task = self._running_tasks.get(transcript_id)
        if task is not None and not task.done():
            await self.cancel_transcript(transcript_id)
            done, _ = await asyncio.wait(
                {task},
                timeout=max(0.0, float(cancellation_timeout_seconds)),
            )
            if task not in done:
                _wa().logger.warning(f"Refusing to delete transcript while its task is still running: {transcript_id}")
                return "busy", rec
            await asyncio.gather(task, return_exceptions=True)
        elif rec.status == "processing":
            await self.cancel_transcript(transcript_id)

        summary_task = self._summary_tasks.get(transcript_id)
        if summary_task is not None and not summary_task.done():
            summary_task.cancel()
            done, _ = await asyncio.wait(
                {summary_task},
                timeout=max(0.0, float(cancellation_timeout_seconds)),
            )
            if summary_task in done:
                await asyncio.gather(summary_task, return_exceptions=True)
            else:
                _wa().logger.warning(f"Summary task did not stop before transcript deletion: {transcript_id}")

        async def own_and_commit_deletion() -> tuple[TranscriptDeleteStatus, TranscriptRecord]:
            async with self._resume_jobs_lock:
                deletion_pending = rec.step == "Deleting"
                try:
                    job = await asyncio.to_thread(
                        self._job_store.get_by_transcript_id,
                        transcript_id,
                    )
                except Exception as exc:
                    _wa().logger.warning(
                        "Failed to inspect persisted job before transcript deletion {}: {}",
                        transcript_id,
                        exc,
                    )
                    return "persistence_error", rec

                if not deletion_pending:
                    if job is not None:
                        self._job_ids_by_transcript[rec.id] = job.id
                        terminal = await self._reconcile_terminal_job_projection(
                            rec,
                            job,
                            cleanup_reason="delete_terminalized",
                            cleanup_source=False,
                        )
                        if terminal != _BackgroundCleanupOutcome.COMPLETE:
                            return "persistence_error", rec
                    rec.step = "Deleting"
                    rec.updated_at = _wa().datetime.now().isoformat()
                    deletion_intent_saved = await self._save_transcript_to_db_async(rec)
                    if deletion_intent_saved is False:
                        return "persistence_error", rec

                self._mark_transcript_deleted(transcript_id)
                self._startup_orphan_admissions[transcript_id] = rec
                return await self._commit_transcript_deletion(rec)

        result, pending_cancel = await await_with_delayed_cancellation(own_and_commit_deletion())
        if result[0] == "persistence_error":
            self._schedule_retry_scan(self._job_retry_base_seconds)
        if pending_cancel is not None:
            raise pending_cancel
        return result

    def list_microphones(self) -> list[dict[str, str]]:
        """List available microphone devices.

        Returns devices with:
        - deviceId: The device name (stable across reboots, used for persistence)
        - label: Display label (may include "(Default)" suffix)

        Uses a single active host API to avoid cross-host duplicate entries.
        """
        if self._device_monitor_enabled:
            try:
                devices = self._device_monitor.get_devices()
                if devices:
                    return devices
            except Exception as exc:
                _wa().logger.debug(f"[DeviceMonitor] fallback to direct listing: {exc}")

        try:
            import sounddevice as sd  # type: ignore
        except Exception:  # pragma: no cover - optional runtime dep
            return [{"deviceId": "default", "label": "Default"}]

        devices: list[dict[str, str]] = [{"deviceId": "default", "label": "Default"}]

        sample_rate = int(getattr(_wa().Config, "SAMPLE_RATE", 16000) or 16000)
        channels = max(1, int(getattr(_wa().Config, "CHANNELS", 1) or 1))
        with get_device_guard_lock():
            entries = _wa().list_unique_input_microphones(
                sd,
                sample_rate=sample_rate,
                channels=channels,
            )
        for entry in entries:
            label = f"{entry.name} (Default)" if entry.is_default else entry.name
            devices.append({"deviceId": entry.name, "label": label})

        return devices

    def resolve_microphone_state(self, devices: list[dict[str, str]]) -> dict[str, Any]:
        """Resolve effective microphone and favorite availability against enumerated devices."""
        selected = _wa().Config.MIC_DEVICE or "default"
        favorite = _wa().Config.FAVORITE_MIC or ""
        available_ids = [d.get("deviceId") for d in devices if d.get("deviceId")]
        available = set(available_ids)
        normalized_to_id: dict[str, str] = {}
        for dev_id in available_ids:
            norm = normalize_device_name(dev_id)
            if norm and norm not in normalized_to_id:
                normalized_to_id[norm] = dev_id

        def resolve_device_id(device_id: str) -> str | None:
            if not device_id or device_id == "default":
                return None
            if device_id in available:
                return device_id
            norm = normalize_device_name(device_id)
            if norm in normalized_to_id:
                return normalized_to_id[norm]
            try:
                idx = int(device_id)
            except TypeError, ValueError:
                return None
            try:
                import sounddevice as sd  # type: ignore

                with get_device_guard_lock():
                    info = sd.query_devices(device=idx, kind="input")
                name = info.get("name")
                if name:
                    if name in available:
                        return name
                    name_norm = normalize_device_name(name)
                    if name_norm in normalized_to_id:
                        return normalized_to_id[name_norm]
            except Exception:
                return None
            return None

        selected_is_default = selected in ("", "default", None)
        selected_name = resolve_device_id(selected) if not selected_is_default else None
        selected_available = bool(selected_name)

        favorite_name = resolve_device_id(favorite) if favorite and favorite != "default" else None
        favorite_mic_available = bool(favorite_name)
        resolved_favorite = favorite_name or ""

        if favorite_name:
            resolved_mic = favorite_name
        elif selected_available:
            resolved_mic = selected_name  # type: ignore[assignment]
        else:
            first_available = next(
                (dev_id for dev_id in available_ids if dev_id and dev_id != "default"),
                None,
            )
            resolved_mic = first_available or "default"

        return {
            "resolvedMicDevice": resolved_mic,
            "resolvedFavoriteMic": resolved_favorite,
            "favoriteMicAvailable": favorite_mic_available,
        }

    def microphones_snapshot(self) -> dict[str, Any]:
        """Return enumerated microphone devices together with hardware-resolved selection state."""
        devices = self.list_microphones()
        return {
            "devices": devices,
            **self.resolve_microphone_state(devices),
        }

    def request_microphone_refresh(self, hint_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """Schedule a safe microphone refresh from an external device-change hint."""
        if self._device_monitor_enabled:
            native_hint = _wa()._normalize_microphone_refresh_hint(hint_payload)
            if native_hint is not None:
                return dict(self._device_monitor.request_native_refresh(native_hint))
            self._device_monitor.request_refresh()
            return {"scheduled": True, "deviceMonitor": "running"}
        return {"scheduled": False, "deviceMonitor": "disabled"}

    async def recent_transcripts_for_tray(self) -> dict[str, Any]:
        return await asyncio.to_thread(self._transcript_artifacts.list_recent_for_tray)

    async def transcript_for_tray_copy(self, transcript_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._transcript_artifacts.read_for_tray_copy, transcript_id)

    def _include_transcript_activity(self, item: dict[str, Any]) -> None:
        # A search result may come from SQLite even for a running transcript.
        # Overlay the current in-memory sample without persisting it.
        media = item.get("type") in ("file", "youtube")
        if media and item.get("status") == "processing":
            record = self._get_history_record(item["id"])
            if record and record.media_progress_active and record._media_progress.sample:
                item["progress"] = record._media_progress.sample.public()
        # Pending is durable, the worker is process-local. A restart can
        # leave a retryable summary behind in both history and detail.
        if item.get("summaryStatus") == "pending":
            item["summaryRunning"] = self._summary_running(item["id"])
            owner = self._summary_tasks.get(item["id"])
            if media and item.get("status") == "completed" and owner is not None and not owner.done():
                record = self._get_history_record(item["id"])
                stamp = (
                    record.summary_updated_at
                    if record and record.summary_status == "pending"
                    else item.get("summaryUpdatedAt")
                )
                try:
                    started = datetime.fromisoformat(str(stamp)).astimezone(UTC).isoformat()
                except ValueError, OverflowError, OSError:
                    return
                item["progress"] = MediaProgressSample("summary", started, started).public()

    async def list_transcripts(
        self,
        *,
        include_content: bool = False,
        query: str = "",
        transcript_type: str = "",
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Render only the requested slice of active jobs, then fill it from SQLite."""
        query = str(query or "").strip()
        transcript_type = str(transcript_type or "").strip().lower()
        if len(query) > _wa()._TRANSCRIPT_SEARCH_MAX_CHARS:
            raise ValueError(f"Transcript search exceeds {_wa()._TRANSCRIPT_SEARCH_MAX_CHARS} characters")
        if transcript_type not in _wa()._TRANSCRIPT_TYPES:
            raise ValueError("Invalid transcript type")

        # Clamp pagination to reasonable bounds.
        limit = max(1, min(100, limit))
        offset = max(0, min(_wa()._TRANSCRIPT_OFFSET_MAX, offset))

        # Search only running jobs for text not yet indexed by SQLite. The ordinary
        # list also shows incomplete jobs waiting for a retry without a running task.
        query = query.lower()
        candidates = (
            (self._history_by_id.get(key) for key in self._running_tasks) if query else self._history_by_id.values()
        )
        active = [
            rec
            for rec in candidates
            if rec is not None
            and rec.status in ("processing", "recording")
            and (not transcript_type or rec.type == transcript_type)
            and (not query or query in f"{rec.title or ''} {rec.channel or ''} {rec._preview or ''}".lower())
        ]
        if query and active:
            persisted = await asyncio.to_thread(_wa().db.existing_transcript_ids, [rec.id for rec in active if rec.id])
            active = [rec for rec in active if rec.id not in persisted]
        elif not query:
            active.sort(key=lambda rec: rec.created_at, reverse=True)

        items = [rec.to_public(include_content=include_content) for rec in active[offset : offset + limit]]
        page = {"transcript_type": transcript_type, "offset": max(0, offset - len(active)), "limit": limit - len(items)}
        if query:
            result = await asyncio.to_thread(_wa().db.search_transcript_metadata, query, **page)
        else:
            result = await asyncio.to_thread(
                _wa().db.load_transcript_metadata_page,
                include_incomplete=True,
                exclude_ids=tuple(rec.id for rec in active if rec.id),
                **page,
            )
        items.extend(result.get("items", []))
        for item in items:
            self._include_transcript_activity(item)
        total = len(active) + int(result.get("total", 0))
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "hasMore": offset + len(items) < total,
        }

    async def _read_transcript_source(self, transcript_id: str) -> TranscriptRecord | dict[str, Any] | None:
        """Share content reads between the public detail response and internal consumers."""
        if self.transcript_was_deleted(transcript_id):
            return None
        rec = self._get_history_record(transcript_id)
        if rec is not None and rec._content_loaded and rec._summary_loaded:
            return rec
        stored = await asyncio.to_thread(_wa().db.get_transcript, transcript_id)
        if self.transcript_was_deleted(transcript_id):
            return None
        # The live record may have been replaced or populated during the read.
        rec = self._get_history_record(transcript_id)
        if rec is None:
            return stored
        if stored and not rec._content_loaded:
            rec.content = stored.get("content", rec.content)
            rec._preview = rec._preview or stored.get("preview") or ""
            rec._content_loaded = True
        if stored and not rec._summary_loaded:
            rec.summary = stored.get("summary", rec.summary)
            rec.summary_format = stored.get("summaryFormat", rec.summary_format)
            rec.summary_status = stored.get("summaryStatus", rec.summary_status)
            rec.summary_error = stored.get("summaryError", rec.summary_error)
            rec.summary_updated_at = stored.get("summaryUpdatedAt", rec.summary_updated_at)
            rec._summary_loaded = True
        return rec

    async def transcript_recovery(self, transcript_id: str) -> TranscriptRecovery | None:
        """Check eligibility without loading transcript bodies or processing evidence."""
        if self.transcript_was_deleted(transcript_id):
            return None
        state = None
        if not self.has_transcript_record(transcript_id):
            state = await asyncio.to_thread(_wa().db.get_transcript_state, transcript_id)
            if self.transcript_was_deleted(transcript_id):
                return None
        record = self._get_history_record(transcript_id)
        if record is not None:
            if record.step == "Deleting":
                return None
            state = (record.type, record.status)
        if state is None:
            return None
        kind, status = state
        available = False
        if kind in ("file", "youtube") and status in ("failed", "stopped"):
            available = await asyncio.to_thread(self._job_store.transcript_resume_available, transcript_id)
            # A deletion or resume may have won while the worker checked the source.
            current = self._get_history_record(transcript_id)
            if self.transcript_was_deleted(transcript_id) or (current is not None and current.step == "Deleting"):
                return None
            if current is not None and (current.type, current.status) != state:
                return TranscriptRecovery(transcript_id, current.type, current.status, False)
        return TranscriptRecovery(transcript_id, kind, status, available)

    def _transcript_detail_fields(self, transcript_id: str) -> dict[str, Any]:
        """Collect the UI-only fields in one worker, exposing only supported evidence."""
        fields: dict[str, Any] = {"resumeAvailable": self._job_store.transcript_resume_available(transcript_id)}
        if self._transcript_artifacts is None:
            return fields
        evidence = self._transcript_artifacts.get_completion_evidence(transcript_id)
        fallback = evidence.get("diarizationFallback")
        fields["diarizationFallback"] = fallback if fallback == "diarization_unavailable" else None
        raw_warnings = evidence.get("chunkBoundaryWarnings")
        indexes = ("leftPartIndex", "rightPartIndex", "startMs", "endMs")
        warnings = []
        for warning in raw_warnings if isinstance(raw_warnings, list) else []:
            if (
                isinstance(warning, dict)
                and warning.get("code") in ("overlap_conflicting_words", "overlap_missing_word_timestamps")
                and all(type(warning.get(key)) is int and warning[key] >= 0 for key in indexes)
            ):
                warnings.append({"code": warning["code"], **{key: warning[key] for key in indexes}})
        fields["chunkBoundaryWarnings"] = warnings
        return fields

    async def transcript_status(self, transcript_id: str) -> dict[str, Any] | None:
        """Return compact revision/progress fields without reading full transcript bodies."""
        if self.transcript_was_deleted(transcript_id):
            return None
        record = self._get_history_record(transcript_id)
        if record is not None:
            if record.step == "Deleting":
                return None
            if record._content_loaded and record._summary_loaded:
                result: dict[str, Any] = {
                    "id": record.id,
                    "type": record.type,
                    "status": record.status,
                    "step": record.step or "",
                    "updatedAt": record.updated_at or "",
                    "summaryFormat": record.summary_format or "markdown",
                    "summaryStatus": record.summary_status or "idle",
                    "summaryError": record.summary_error or "",
                    "summaryUpdatedAt": record.summary_updated_at or "",
                    "contentLength": len(record.content or ""),
                    "summaryLength": len(record.summary or ""),
                }
                self._include_transcript_activity(result)
                return result
        stored = await asyncio.to_thread(_wa().db.get_transcript_status, transcript_id)
        if stored is None or self.transcript_was_deleted(transcript_id):
            return None
        current = self._get_history_record(transcript_id)
        if current is not None and current.step == "Deleting":
            return None
        self._include_transcript_activity(stored)
        return stored

    async def get_transcript(self, transcript_id: str) -> dict[str, Any] | None:
        """Return full content with current checkpoint availability and public processing notices."""
        source = await self._read_transcript_source(transcript_id)
        if source is None:
            return None
        fields = await asyncio.to_thread(self._transcript_detail_fields, transcript_id)
        if self.transcript_was_deleted(transcript_id):
            return None
        result = source.to_public(include_content=True) if isinstance(source, TranscriptRecord) else source
        result.update(fields)
        self._include_transcript_activity(result)
        return result
