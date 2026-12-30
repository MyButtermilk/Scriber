"""Runtime, validation, export, duration, and hotkey helpers for src.web_api."""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from aiohttp import web

from src import cohere_model as cohere
from src.api.file_transcription_routes import UPLOAD_COMPRESSION_THRESHOLD_BYTES
from src.api.meeting_artifact_routes import MeetingDocumentRenderCommand
from src.api.transcript_routes import TranscriptDocumentRenderCommand
from src.api.upload_policy import file_upload_limits, format_upload_limit
from src.core.provider_errors import OnnxModelMissing
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.env_values import env_float
from src.runtime.ffmpeg_commands import ffprobe_duration_args
from src.runtime.provider_replay import ProviderReplayConflict
from src.runtime.subprocess_utils import hidden_subprocess_kwargs
from src.soniox_region import normalize_soniox_region
from src.transcript_artifacts import duration_label_to_ms
from src.youtube_api import format_duration as _format_duration


def _wa() -> Any:
    return sys.modules["src.web_api"]


def _meeting_device_test_max_duration_ms() -> int:
    """Return the shell-configured, fail-closed local diagnostic duration."""

    raw = str(_wa().os.environ.get("SCRIBER_MEETING_DEVICE_TEST_MAX_DURATION_MS", "")).strip()
    if not raw:
        return _wa()._MEETING_DEVICE_TEST_DEFAULT_MAX_DURATION_MS
    try:
        configured = int(raw)
    except ValueError:
        return _wa()._MEETING_DEVICE_TEST_DEFAULT_MAX_DURATION_MS
    if not (
        _wa()._MEETING_DEVICE_TEST_DEFAULT_MAX_DURATION_MS
        <= configured
        <= _wa()._MEETING_DEVICE_TEST_ABSOLUTE_MAX_DURATION_MS
    ):
        return _wa()._MEETING_DEVICE_TEST_DEFAULT_MAX_DURATION_MS
    return configured


async def _capture_provider_replay_injection_target(
    *,
    expected_process_id: int,
    expected_creation_time_100ns: int,
) -> Any:
    """Capture the exact still-foreground target after the heavy import.

    The same immutable guard is then revalidated by ``TextInjector`` before
    clipboard mutation, before Ctrl+V, and after paste dispatch.
    """

    await asyncio.to_thread(_wa()._load_scriber_pipeline_runtime)
    from src.injector import InjectionTargetGuard, _active_foreground_target_snapshot

    snapshot = _active_foreground_target_snapshot()
    if (
        snapshot is None
        or snapshot.process_id != int(expected_process_id)
        or snapshot.process_creation_time_100ns != int(expected_creation_time_100ns)
        or not snapshot.title
        or not snapshot.window_handle
    ):
        raise ProviderReplayConflict("provider replay target is not the active foreground generation")
    return InjectionTargetGuard(
        title=snapshot.title,
        process_id=snapshot.process_id,
        process_creation_time_100ns=snapshot.process_creation_time_100ns,
        window_handle=snapshot.window_handle,
    )


def _validate_settings_text_lengths(payload: dict[str, Any]) -> None:
    """Reject oversized persisted settings before any runtime value is mutated."""
    prompt_fields = {"customVocab", "summarizationPrompt", "postProcessingPrompt"}
    for setting_name, value in payload.items():
        if setting_name == "apiKeys" or not isinstance(value, str):
            continue
        limit = _wa()._SETTINGS_PROMPT_MAX_BYTES if setting_name in prompt_fields else _wa()._SETTINGS_TEXT_MAX_BYTES
        if len(value.encode("utf-8")) > limit:
            raise ValueError(f"{setting_name} exceeds the {limit}-byte settings limit")

    api_keys = payload.get("apiKeys")
    if not isinstance(api_keys, dict):
        return
    for setting_name, value in api_keys.items():
        if isinstance(value, str) and len(value.encode("utf-8")) > _wa()._SETTINGS_SECRET_MAX_BYTES:
            raise ValueError(
                f"apiKeys.{setting_name} exceeds the {_wa()._SETTINGS_SECRET_MAX_BYTES}-byte settings limit"
            )


def _meeting_transcription_mode(meeting: dict[str, Any] | None = None) -> str:
    raw = meeting.get("transcriptionMode") if isinstance(meeting, dict) else _wa().Config.MEETING_TRANSCRIPTION_MODE
    normalized = str(raw or "live_final").strip().lower()
    return normalized if normalized in _wa()._MEETING_TRANSCRIPTION_MODES else "live_final"


def _meeting_live_preview_enabled(meeting: dict[str, Any]) -> bool:
    return _meeting_transcription_mode(meeting) == "live_final"


def _meeting_stt_cost_estimate(provider: str, mode: str) -> dict[str, Any]:
    provider_key = str(provider or "").strip().lower()
    normalized_mode = mode if mode in _wa()._MEETING_TRANSCRIPTION_MODES else "live_final"
    final_pricing = _wa()._MEETING_FINAL_COSTS.get(provider_key, {})
    per_track = final_pricing.get("perTrackHourUsd")
    final_cost = None
    single_track_final_cost = None
    if isinstance(per_track, (int, float)):
        single_track_final_cost = round(
            float(per_track) + float(final_pricing.get("systemDiarizationHourUsd") or 0.0),
            2,
        )
        final_cost = round(
            float(per_track) * 2.0 + float(final_pricing.get("systemDiarizationHourUsd") or 0.0),
            2,
        )
    live_cost = (
        round(_wa()._MEETING_LIVE_SONIOX_USD_PER_TRACK_HOUR * 2.0, 2) if normalized_mode == "live_final" else 0.0
    )
    total_cost = round(final_cost + live_cost, 2) if final_cost is not None else None
    sources = []
    if normalized_mode == "live_final":
        sources.append({"label": "Soniox Realtime pricing", "url": "https://soniox.com/pricing"})
    final_url = str(final_pricing.get("pricingUrl") or "")
    if final_url and all(item["url"] != final_url for item in sources):
        sources.append({"label": f"{_service_label(provider_key)} pricing", "url": final_url})
    return {
        "currency": "USD",
        "pricingUpdatedAt": "2026-12-04"
        if provider_key in {"azure_mai", "openrouter_stt"}
        else _wa()._MEETING_PRICING_UPDATED_AT,
        "audioTrackAssumption": 2,
        "livePreviewPerMeetingHour": round(_wa()._MEETING_LIVE_SONIOX_USD_PER_TRACK_HOUR * 2.0, 2),
        "livePerMeetingHour": live_cost,
        "finalPerMeetingHour": final_cost,
        "singleTrackFinalPerAudioHour": single_track_final_cost,
        "totalPerMeetingHour": total_cost,
        "estimateKind": str(final_pricing.get("estimateKind") or "unavailable"),
        "sources": sources,
        "assumption": (
            "Estimate for one hour with separate microphone and system-audio tracks. "
            "Actual invoices can vary with speech volume, token output, plan, taxes, retries, and provider changes."
            + (
                " Deepgram uses the conservative multilingual Nova-3 rate; a fixed monolingual language can cost less."
                if provider_key == "deepgram_async"
                else ""
            )
            + (
                " Azure MAI-Transcribe-2.5 launch pricing applies through December 31, 2026."
                if provider_key == "azure_mai"
                else ""
            )
        ),
    }


def _normalize_input_warning_actions(actions: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    if not actions:
        return []
    normalized: list[dict[str, str]] = []
    for action in actions:
        if not isinstance(action, dict):
            continue
        action_id = str(action.get("id", "")).strip()
        label = str(action.get("label", "")).strip()
        uri = str(action.get("uri", "")).strip()
        if not action_id or not label or not uri:
            continue
        normalized.append(
            {
                "id": action_id,
                "label": label,
                "uri": uri,
            }
        )
    return normalized


def _input_warning_actions_for_code(code: str) -> list[dict[str, str]]:
    template = _wa()._INPUT_WARNING_ACTIONS_BY_CODE.get(str(code or "").strip(), ())
    return [dict(action) for action in template]


def _safe_work_directory_component(value: str) -> str:
    candidate = str(value or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", candidate):
        return candidate
    return hashlib.sha256(candidate.encode("utf-8", errors="replace")).hexdigest()[:32]


def _audio_engine_feature_flags() -> dict[str, Any]:
    raw_requested = (_wa().os.getenv(_wa()._AUDIO_ENGINE_ENV, "rust-wasapi") or "").strip().lower()
    requested = "rust-wasapi"
    # Active Rust capture is driven through the Tauri shell IPC sidecar. The
    # legacy module-level flag is kept for older harnesses. Python capture is no
    # longer a fallback path; activeCapture diagnostics prove whether the sidecar
    # delivered frames for a recording.
    rust_available = bool(_wa()._RUST_AUDIO_PROTOTYPE_AVAILABLE or _wa().shell_ipc_available())

    return {
        "audioEngine": "rust-wasapi",
        "requestedAudioEngine": requested,
        "rawRequestedAudioEngine": raw_requested,
        "rustAudioRequested": True,
        "rustAudioAvailable": rust_available,
        "pythonAudioFallbackAvailable": False,
    }


def _env_flag_enabled(name: str) -> bool:
    return (_wa().os.getenv(name, "") or "").strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _env_flag_override(name: str) -> bool | None:
    raw = (_wa().os.getenv(name, "") or "").strip().lower()
    if raw in {"0", "false", "no", "off", "disabled"}:
        return False
    if raw in {"1", "true", "yes", "on", "enabled"}:
        return True
    return None


def _prewarm_models_on_startup() -> bool:
    override = _env_flag_override("SCRIBER_PREWARM_MODELS_ON_STARTUP")
    if override is not None:
        return override
    return bool(_wa().Config.MIC_ALWAYS_ON)


def _prewarm_stt_on_startup() -> bool:
    override = _env_flag_override("SCRIBER_PREWARM_STT_ON_STARTUP")
    if override is not None:
        return override
    return bool(_wa().Config.MIC_ALWAYS_ON)


def _should_force_process_exit_after_shutdown() -> bool:
    raw = (_wa().os.getenv(_wa()._FORCE_EXIT_AFTER_SHUTDOWN_ENV, "") or "").strip().lower()
    if raw in {"0", "false", "no", "off", "disabled"}:
        return False
    if raw in {"1", "true", "yes", "on", "enabled"}:
        return True
    return (
        _wa().is_frozen() and (_wa().os.getenv(_wa()._RUNTIME_MODE_ENV, "") or "").strip().lower() == "tauri-supervised"
    )


def _is_expected_windows_proactor_disconnect(context: dict[str, Any]) -> bool:
    if _wa().os.name != "nt":
        return False
    exc = context.get("exception")
    if not isinstance(exc, ConnectionResetError):
        return False
    error_code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
    if error_code != 10054:
        return False
    callback_context = " ".join(str(context.get(key) or "") for key in ("message", "handle", "callback"))
    return "_ProactorBasePipeTransport._call_connection_lost" in callback_context


def _backend_loop_exception_handler(
    previous_handler: Callable[[asyncio.AbstractEventLoop, dict[str, Any]], None] | None,
) -> Callable[[asyncio.AbstractEventLoop, dict[str, Any]], None]:
    def handle_loop_exception(
        loop: asyncio.AbstractEventLoop,
        context: dict[str, Any],
    ) -> None:
        if _is_expected_windows_proactor_disconnect(context):
            _wa().logger.debug("Suppressed expected Windows connection reset during transport cleanup")
            return
        if previous_handler is not None:
            previous_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    return handle_loop_exception


def _force_process_exit_after_shutdown_timeout_seconds() -> float:
    return env_float(_wa()._FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_ENV, 5.0, minimum=0.5, maximum=30.0)


def _arm_force_process_exit_after_shutdown() -> threading.Timer:
    timeout_seconds = _wa()._force_process_exit_after_shutdown_timeout_seconds()

    def _force_exit() -> None:
        _wa().logger.warning(f"Forcing Scriber backend process exit after shutdown timeout ({timeout_seconds:g}s)")
        _wa().os._exit(0)

    timer = threading.Timer(timeout_seconds, _force_exit)
    timer.daemon = True
    timer.start()
    return timer


def _rust_audio_probe_requested() -> bool:
    return bool(_audio_engine_feature_flags()["rustAudioRequested"]) or _env_flag_enabled(_wa()._RUST_AUDIO_PROBE_ENV)


def _native_device_event_feature_flags() -> dict[str, Any]:
    requested = (_wa().os.getenv(_wa()._NATIVE_DEVICE_EVENTS_ENV, "auto") or "auto").strip().lower()
    aliases = {
        "": "auto",
        "true": "1",
        "yes": "1",
        "on": "1",
        "enabled": "1",
        "false": "0",
        "no": "0",
        "off": "0",
        "disabled": "0",
    }
    requested = aliases.get(requested, requested)
    if requested not in _wa()._NATIVE_DEVICE_EVENT_VALUES:
        requested = "auto"

    if requested == "0":
        effective = "disabled"
    elif requested == "1":
        effective = "enabled"
    else:
        effective = "auto"

    return {
        "nativeDeviceEvents": effective,
        "requestedNativeDeviceEvents": requested,
        "nativeDeviceEventsRequested": requested != "0",
    }


def _runtime_feature_flags() -> dict[str, Any]:
    return {
        **_audio_engine_feature_flags(),
        **_native_device_event_feature_flags(),
    }


def _default_rust_audio_cooldown_seconds() -> float:
    raw = os.getenv("SCRIBER_RUST_AUDIO_FAILURE_COOLDOWN_SEC", "60")
    try:
        value = float(raw)
        if not math.isfinite(value):
            return 60.0
        return max(0.0, min(3600.0, value))
    except TypeError, ValueError:
        return 60.0


def _rust_audio_fallback_circuit_diagnostics() -> dict[str, Any]:
    if "src.microphone" not in sys.modules:
        return {
            "available": True,
            "open": False,
            "reason": "",
            "remainingSeconds": None,
            "cooldownSeconds": _default_rust_audio_cooldown_seconds(),
        }
    try:
        from src.microphone import rust_audio_fallback_circuit_diagnostics

        payload = rust_audio_fallback_circuit_diagnostics()
        if isinstance(payload, dict):
            return payload
    except Exception as exc:
        return {
            "available": False,
            "open": False,
            "reason": f"unavailable:{type(exc).__name__}",
            "remainingSeconds": None,
            "cooldownSeconds": None,
        }
    return {
        "available": False,
        "open": False,
        "reason": "unavailable:invalidPayload",
        "remainingSeconds": None,
        "cooldownSeconds": None,
    }


def _bounded_hint_string(value: Any, *, default: str = "") -> str:
    text = str(value or "").strip()
    if not text:
        return default
    return text[: _wa()._NATIVE_REFRESH_STRING_LIMIT]


def _normalize_microphone_refresh_hint(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    if not payload:
        return None

    flow = _bounded_hint_string(payload.get("flow"), default="unknown").lower()
    flow_aliases = {
        "0": "render",
        "1": "capture",
        "2": "all",
        "input": "capture",
        "output": "render",
    }
    flow = flow_aliases.get(flow, flow)
    if flow not in {"capture", "render", "all", "unknown"}:
        flow = "unknown"

    force_value = payload.get("forcePortAudioRefresh", True)
    force_portaudio_refresh = bool(force_value) if isinstance(force_value, bool) else True

    hint: dict[str, Any] = {
        "source": _bounded_hint_string(payload.get("source"), default="native"),
        "eventKind": _bounded_hint_string(payload.get("eventKind"), default="unknown"),
        "flow": flow,
        "role": _bounded_hint_string(payload.get("role"), default="unknown").lower(),
        "endpointIdHash": _bounded_hint_string(payload.get("endpointIdHash")),
        "forcePortAudioRefresh": force_portaudio_refresh,
    }
    native_timestamp_ms = payload.get("nativeTimestampMs")
    if isinstance(native_timestamp_ms, (int, float)) and not isinstance(native_timestamp_ms, bool):
        hint["nativeTimestampMs"] = max(0, int(native_timestamp_ms))
    return hint


def _request_requires_session_token(request: web.Request) -> bool:
    path = request.path
    if path == "/api/calendar/outlook/callback":
        # OAuth callback is protected by a single-use high-entropy PKCE state value.
        return False
    return path == "/ws" or path.startswith("/api/")


def _frontend_dist_candidates() -> list[Path]:
    candidates: list[Path] = []

    raw = _wa().os.getenv(_wa()._FRONTEND_DIST_DIR_ENV, "").strip()
    if raw:
        candidates.append(Path(raw).expanduser())

    bases: list[Path] = []
    if not _wa().is_frozen():
        bases.append(_wa().repo_root())

    for base in bases:
        candidates.extend(
            [
                base / "Frontend" / "dist" / "public",
                base / "frontend" / "dist" / "public",
                base / "dist" / "public",
                base / "public",
            ]
        )

    resolved: list[Path] = []
    for candidate in candidates:
        try:
            path = candidate.expanduser().resolve()
        except Exception:
            continue
        if path not in resolved:
            resolved.append(path)
    return resolved


def _frontend_dist_dir() -> Path | None:
    for candidate in _wa()._frontend_dist_candidates():
        if (candidate / "index.html").is_file():
            return candidate
    return None


def _frontend_file_for_request(frontend_root: Path, request_path: str) -> Path | None:
    root = frontend_root.resolve()
    clean_path = (request_path or "/").lstrip("/")
    if not clean_path:
        return root / "index.html"

    candidate = (root / clean_path).resolve()
    try:
        if not candidate.is_relative_to(root):
            return None
    except ValueError:
        return None

    if candidate.is_file():
        return candidate
    if Path(clean_path).suffix:
        return None
    return root / "index.html"


def _validate_mode(raw_mode: str) -> str:
    mode = (raw_mode or "").strip().lower()
    if mode not in _wa()._VALID_MODES:
        raise ValueError(f"Invalid mode '{raw_mode}'. Allowed: {', '.join(sorted(_wa()._VALID_MODES))}")
    return mode


def _validate_soniox_mode(raw_mode: str) -> str:
    mode = (raw_mode or "").strip().lower()
    if mode not in _wa()._VALID_SONIOX_MODES:
        raise ValueError(f"Invalid sonioxMode '{raw_mode}'. Allowed: {', '.join(sorted(_wa()._VALID_SONIOX_MODES))}")
    return mode


def _validate_soniox_region(raw_region: str) -> str:
    return normalize_soniox_region(raw_region, strict=True)


def _validate_default_stt_service(raw_service: str) -> str:
    service = (raw_service or "").strip().lower()
    if not service:
        raise ValueError("defaultSttService must not be empty")
    if service not in _wa()._VALID_STT_SERVICES:
        raise ValueError(
            f"Invalid defaultSttService '{raw_service}'. Allowed: {', '.join(sorted(_wa()._VALID_STT_SERVICES))}"
        )
    return service


def _service_label(provider: str) -> str:
    provider = (provider or "").strip().lower()
    return (
        _wa().Config.SERVICE_LABELS.get(provider)
        or _wa().Config.SERVICE_LABELS.get(provider.split("_", 1)[0])
        or provider
        or "STT provider"
    )


def release_idle_cohere() -> None:
    """Let cloud-only sessions keep the local recognition stack unimported."""
    release = getattr(sys.modules.get("src.onnx_stt"), "release_idle_model", None)
    if release is not None:
        release(cohere.MODEL_ID)


def _provider_readiness_error(provider: str, *, model: str | None = None) -> str | None:
    provider = (provider or "").strip().lower()
    if provider == "onnx_local":
        try:
            from src.onnx_stt import is_onnx_available

            if is_onnx_available():
                if (model or _wa().Config.ONNX_MODEL) == cohere.MODEL_ID:
                    from src.onnx_stt import is_model_downloaded

                    if not is_model_downloaded(cohere.MODEL_ID):
                        return cohere.MISSING_ERROR
                return None
        except Exception:
            pass
        return "Local ONNX transcription is unavailable in this Scriber build. Switch provider or install a build with local ONNX support."

    api_key_attr = _wa().Config.SERVICE_API_KEY_MAP.get(provider)
    if api_key_attr and not _wa().Config.get_api_key(provider).strip():
        return f"{_service_label(provider)} API Key is missing."
    return None


def _validate_provider_ready(provider: str, *, model: str | None = None) -> None:
    error = (
        _wa()._provider_readiness_error(provider, model=model) if model else _wa()._provider_readiness_error(provider)
    )
    if error == OnnxModelMissing.message and (provider or "").strip().lower() == "onnx_local":
        raise OnnxModelMissing()
    if error:
        raise RuntimeError(error)


def _meeting_llm_model_ready(model: str) -> bool:
    normalized = str(model or "").strip()
    if normalized.startswith("gpt-"):
        return bool(_wa().Config.OPENAI_API_KEY)
    if normalized.startswith("gemini-"):
        return bool(_wa().Config.GOOGLE_API_KEY)
    if normalized.startswith("cerebras/"):
        return bool(_wa().Config.CEREBRAS_API_KEY)
    if normalized == "muse-spark-1.3":
        return bool(getattr(_wa().Config, "MODEL_API_KEY", ""))
    if normalized == "celeris-1":
        return bool(_wa().Config.CELERIS_API_KEY)
    return "/" in normalized and bool(_wa().Config.OPENROUTER_API_KEY)


def _validate_local_provider_ready(provider: str, *, model: str | None = None) -> None:
    if (provider or "").strip().lower() == "onnx_local":
        _wa()._validate_provider_ready("onnx_local", model=model)


class _TranscriptionValidationError(ValueError):
    """Application-authored media guidance, distinct from untrusted provider errors."""


def _raise_empty_transcript(provider: str, workflow: str) -> None:
    label = _service_label(provider)
    raise _TranscriptionValidationError(
        f"Audio could not be processed by {label}: provider returned no transcript text "
        f"for this {workflow}. Try a clearer or longer file, or switch provider."
    )


def _validate_summarization_model(raw_model: str) -> str:
    model = (raw_model or "").strip()
    if not model:
        raise ValueError("summarizationModel must not be empty")
    if (
        model in _wa()._VALID_SUMMARIZATION_MODELS or model.startswith(_wa()._VALID_DIRECT_SUMMARIZATION_MODEL_PREFIXES)
    ) and re.fullmatch(r"[A-Za-z0-9._-]+", model):
        return model
    if model in _wa()._VALID_ROUTED_OPENROUTER_MODELS:
        return model
    if _wa()._CANONICAL_PROVIDER_MODEL_RE.fullmatch(model):
        # ``cerebras/*`` remains a direct Cerebras route. Every other canonical
        # provider/model slug is an OpenRouter model and is normalized to Nitro
        # only when the request is built.
        return model
    raise ValueError(
        f"Invalid summarizationModel '{raw_model}'. Use a supported direct model or a canonical author/model code."
    )


def _validate_post_processing_fallback_model(raw_model: str) -> str:
    model = (raw_model or "").strip()
    if not model:
        raise ValueError("postProcessingFallbackModel must not be empty")
    if not re.fullmatch(r"[A-Za-z0-9._:/-]+", model):
        raise ValueError(
            "Invalid postProcessingFallbackModel format. Allowed characters: letters, numbers, dot, "
            "underscore, slash, colon, hyphen."
        )
    allowed_models = tuple(getattr(_wa().Config, "POST_PROCESSING_FALLBACK_MODELS", ()))
    if model not in allowed_models:
        allowed = ", ".join(allowed_models)
        raise ValueError(f"Unsupported postProcessingFallbackModel '{raw_model}'. Choose one of: {allowed}")
    return model


def _validate_onnx_selection(raw_model: str, raw_quantization: str) -> tuple[str, str]:
    from src.onnx_catalog import ONNX_MODELS

    model = (raw_model or "").strip()
    info = ONNX_MODELS.get(model)
    if not info:
        raise ValueError(f"Unknown ONNX model '{raw_model}'")
    quantization = (raw_quantization or "").strip().lower()
    supported = list(info.get("supported_quantizations") or ["int8", "fp32"])
    if quantization not in supported:
        raise ValueError(
            f"Quantization '{raw_quantization}' is not supported for {model}. Allowed: {', '.join(supported)}"
        )
    return model, quantization


def _payload_bool(payload: dict[str, Any], key: str) -> bool | None:
    value = payload.get(key)
    return value if isinstance(value, bool) else None


def _normalize_upload_provider(provider: str | None) -> str:
    return (provider or "").strip().lower()


def _configured_file_upload_provider() -> str:
    provider = _normalize_upload_provider(_wa().Config.DEFAULT_STT_SERVICE)
    if provider == "soniox" and (_wa().Config.SONIOX_MODE or "").strip().lower() == "async":
        return "soniox_async"
    return provider


def _build_file_upload_limits(provider: str | None = None) -> dict[str, Any]:
    resolved_provider = _normalize_upload_provider(provider) or _configured_file_upload_provider()
    audio_limits = file_upload_limits(resolved_provider, source_is_video=False)
    video_limits = file_upload_limits(resolved_provider, source_is_video=True)
    audio_max_bytes = audio_limits.final_audio.max_bytes
    compression_threshold_bytes = min(UPLOAD_COMPRESSION_THRESHOLD_BYTES, audio_max_bytes)
    return {
        "provider": resolved_provider,
        "providerLabel": _wa().Config.SERVICE_LABELS.get(
            resolved_provider,
            resolved_provider.replace("_", " ").title() if resolved_provider else "Configured provider",
        ),
        "usesDirectProviderLimit": _wa().supports_direct_file_upload(resolved_provider),
        "audioMaxBytes": audio_max_bytes,
        "audioMaxLabel": audio_limits.final_audio.label,
        "rawAudioIngestMaxBytes": audio_limits.ingest.max_bytes if audio_limits.ingest else None,
        "rawAudioIngestMaxLabel": audio_limits.ingest.label if audio_limits.ingest else None,
        "videoMaxBytes": video_limits.ingest.max_bytes if video_limits.ingest else None,
        "videoMaxLabel": video_limits.ingest.label if video_limits.ingest else None,
        "compressionThresholdBytes": compression_threshold_bytes,
        "compressionThresholdLabel": format_upload_limit(compression_threshold_bytes),
    }


async def _await_cleanup_barrier(awaitable: Awaitable[Any]) -> Any:
    """Let cleanup finish even if another cancellation arrives meanwhile."""

    result, pending_cancel = await await_with_delayed_cancellation(awaitable)
    if pending_cancel is not None:
        raise pending_cancel
    return result


def _render_transcript_export(
    *,
    export_format: str,
    title: str,
    content: str,
    summary: str,
    date: str,
    duration: str,
    summary_format: str = "markdown",
    document_labels: dict[str, str] | None = None,
) -> tuple[bytes, str, str]:
    from src.export import export_to_docx, export_to_pdf

    if export_format == "pdf":
        return (
            export_to_pdf(
                title=title or "Transcript",
                content=content,
                summary=summary,
                summary_format=summary_format,
                date=date,
                duration=duration,
                labels=document_labels,
            ),
            "application/pdf",
            "pdf",
        )
    return (
        export_to_docx(
            title=title or "Transcript",
            content=content,
            summary=summary,
            summary_format=summary_format,
            date=date,
            duration=duration,
            labels=document_labels,
        ),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "docx",
    )


async def _render_transcript_export_async(
    *,
    export_format: str,
    title: str,
    content: str,
    summary: str,
    date: str,
    duration: str,
    summary_format: str = "markdown",
    document_labels: dict[str, str] | None = None,
) -> tuple[bytes, str, str]:
    return await to_thread_cancellation_barrier(
        _wa()._render_transcript_export,
        export_format=export_format,
        title=title,
        content=content,
        summary=summary,
        summary_format=summary_format,
        date=date,
        duration=duration,
        document_labels=document_labels,
    )


class _DocumentExportGate:
    """Serialize CPU-heavy document rendering within one backend app."""

    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(1)

    async def render(self, **kwargs: Any) -> tuple[bytes, str, str]:
        async with self._semaphore:
            return await _wa()._render_transcript_export_async(**kwargs)


class _MeetingArtifactDocumentRenderer:
    """Composition adapter from the route command to the shared renderer."""

    def __init__(self, gate: _DocumentExportGate) -> None:
        self._gate = gate

    async def render(
        self,
        command: MeetingDocumentRenderCommand,
    ) -> tuple[bytes, str, str]:
        return await self._gate.render(
            export_format=command.export_format,
            title=command.title,
            content=command.content,
            summary=command.summary,
            date=command.date,
            duration=command.duration,
            document_labels=command.document_labels,
        )


class _TranscriptDocumentRenderer:
    """Composition adapter from transcript export input to the shared renderer."""

    def __init__(self, gate: _DocumentExportGate) -> None:
        self._gate = gate

    async def render(
        self,
        command: TranscriptDocumentRenderCommand,
    ) -> tuple[bytes, str, str]:
        return await self._gate.render(
            export_format=command.export_format,
            title=command.title,
            content=command.content,
            summary=command.summary,
            summary_format=command.summary_format,
            date=command.date,
            duration=command.duration,
            document_labels=command.document_labels,
        )


def _resolved_media_duration_seconds(
    probed_seconds: float | None,
    fallback_label: str,
) -> float:
    """Prefer a fresh ffprobe duration and retain a persisted legacy hint."""
    import math

    try:
        probed = float(probed_seconds) if probed_seconds is not None else 0.0
    except TypeError, ValueError:
        probed = 0.0
    if math.isfinite(probed) and probed > 0.0:
        return probed
    label = str(fallback_label or "").strip()
    if not re.fullmatch(r"\d+(?::\d+){1,2}(?:\.\d+)?", label):
        return 0.0
    return duration_label_to_ms(label, fallback_ms=0) / 1_000.0


def _resolved_artifact_duration_label(
    current_label: str,
    units: Sequence[Any],
    evidence: Mapping[str, Any],
) -> str:
    """Recover terminal duration from the durable provider-stage boundary."""

    try:
        evidence_ms = int(evidence.get("sourceMediaDurationMs") or 0)
    except TypeError, ValueError:
        evidence_ms = 0
    if evidence_ms > 0:
        return _format_duration(evidence_ms / 1_000.0)

    current_seconds = _resolved_media_duration_seconds(None, current_label)
    if current_seconds >= 1.0:
        return _format_duration(current_seconds)

    # Compatibility fallback for durable provider results created before the
    # exact source duration became part of stage evidence. Their normalized
    # units are still immutable and are the only source-free recovery input.
    end_ms = 0
    for unit in units:
        raw_end = unit.get("endMs", unit.get("end_ms", 0)) if isinstance(unit, Mapping) else getattr(unit, "end_ms", 0)
        try:
            end_ms = max(end_ms, int(raw_end or 0))
        except TypeError, ValueError:
            continue
    if end_ms > 0:
        return _format_duration(end_ms / 1_000.0)
    return str(current_label or "--:--").strip() or "--:--"


def _validate_provider_media_duration(
    *,
    provider: str,
    model: str,
    duration_seconds: float,
    workflow_label: str,
) -> None:
    limit_seconds = _wa().meeting_max_duration_seconds(provider, model)
    if limit_seconds is None or duration_seconds <= 0.0 or duration_seconds <= limit_seconds:
        return
    route_model = str(model or "").strip()
    model_suffix = f" ({route_model})" if route_model else ""
    raise _TranscriptionValidationError(
        f"{_service_label(provider)}{model_suffix} accepts {workflow_label} audio up to "
        f"{limit_seconds // 60} minutes; this recording is "
        f"{_format_duration(duration_seconds)}. Choose a compatible transcription model."
    )


def _probe_media_duration_seconds(file_path: Path) -> float | None:
    """Prefer a complete MP3 frame clock over a bitrate-based duration estimate."""
    import math
    import subprocess

    source = Path(file_path)
    if source.suffix.lower() == ".mp3":
        from src.runtime.mp3_frames import mp3_duration_ms

        try:
            return mp3_duration_ms(source, timeout=15) / 1000
        except OSError, subprocess.SubprocessError, RuntimeError, ValueError:
            return None

    ffprobe = _wa().find_media_tool("ffprobe")
    if not ffprobe:
        return None

    cmd = ffprobe_duration_args(ffprobe, file_path)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            **hidden_subprocess_kwargs(),
        )
    except Exception as exc:
        _wa().logger.debug("Media duration probe failed (error_type={})", type(exc).__name__)
        return None

    if proc.returncode != 0:
        return None

    raw = (proc.stdout or "").strip()
    if not raw:
        return None

    try:
        seconds = float(raw.splitlines()[0])
    except TypeError, ValueError:
        return None

    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _format_date_label(ts: datetime) -> str:
    now = _wa().datetime.now(ts.tzinfo)
    today = now.date()
    if ts.date() == today:
        return f"Today, {ts.strftime('%H:%M')}"
    if ts.date() == (today - timedelta(days=1)):
        return "Yesterday"
    return ts.strftime("%Y-%m-%d")


def _live_pipeline_uses_async_finalization(pipeline: Any | None) -> bool:
    service_name = str(getattr(pipeline, "service_name", "") or "")
    return service_name in {
        "elevenlabs",
        "gemini_stt",
        "groq",
        "mistral",
        "mistral_async",
        "openai",
        "openrouter_stt",
        "soniox_async",
        "smallest_async",
        "modulate_async",
        "meta_stt_async",
        "azure_mai",
        "assemblyai",
        "deepgram_async",
        "gladia_async",
        "openai_async",
        "speechmatics_async",
    } or (service_name == "soniox" and _wa().Config.SONIOX_MODE == "async")


def _audio_diagnostics_indicate_silence(diagnostics: dict[str, Any] | None) -> bool:
    if not isinstance(diagnostics, dict):
        return False
    vad_diagnostics = diagnostics.get("pipecatVad")
    if isinstance(vad_diagnostics, dict):
        if bool(vad_diagnostics.get("speechObserved")):
            return False
        try:
            if int(vad_diagnostics.get("speechStartedCount") or 0) > 0:
                return False
        except Exception:
            pass
        if bool(vad_diagnostics.get("enabled")):
            # Treat Pipecat/Silero VAD as authoritative for speech-vs-noise.
            # The legacy RMS heuristic is only a fallback; loud fans and USB
            # camera mics can exceed the RMS threshold without containing speech.
            try:
                audio_frame_count = vad_diagnostics.get("audioFrameCount")
                if audio_frame_count is not None and int(audio_frame_count or 0) <= 0:
                    return False
            except Exception:
                return False
            return True
    try:
        sample_count = int(diagnostics.get("audioLevelSampleCount") or 0)
    except Exception:
        sample_count = 0
    if sample_count < 5:
        return False
    if bool(diagnostics.get("speechObserved")):
        return False
    try:
        max_rms = float(diagnostics.get("maxObservedRms") or 0.0)
    except Exception:
        max_rms = 0.0
    threshold = env_float(_wa()._LIVE_MIC_SILENCE_RMS_THRESHOLD_ENV, 0.0007, minimum=0.0, maximum=0.05)
    return max_rms <= threshold


def _audio_diagnostics_have_pipecat_vad_silence(diagnostics: dict[str, Any] | None) -> bool:
    if not isinstance(diagnostics, dict):
        return False
    vad_diagnostics = diagnostics.get("pipecatVad")
    if not isinstance(vad_diagnostics, dict):
        return False
    if not bool(vad_diagnostics.get("enabled")):
        return False
    if bool(vad_diagnostics.get("speechObserved")):
        return False
    try:
        if int(vad_diagnostics.get("speechStartedCount") or 0) > 0:
            return False
    except Exception:
        return False
    try:
        audio_frame_count = vad_diagnostics.get("audioFrameCount")
        if audio_frame_count is not None and int(audio_frame_count or 0) <= 0:
            return False
    except Exception:
        return False
    return True


def _pipeline_stop_timeout_error(exc: BaseException) -> bool:
    return "transcription did not finish within" in str(exc or "").casefold()


# Names supported by global-hotkey 0.8 on Windows. The shell still checks
# the native parser before releasing a working registration. NumpadEqual
# is deliberately absent because the Windows mapping registers the letter E.
_SHORTCUT_NAMES = frozenset(
    [
        "backquote",
        "backslash",
        "bracketleft",
        "bracketright",
        "pause",
        "pausebreak",
        "comma",
        "equal",
        "minus",
        "period",
        "quote",
        "semicolon",
        "slash",
        "backspace",
        "capslock",
        "enter",
        "space",
        "tab",
        "delete",
        "end",
        "home",
        "insert",
        "pagedown",
        "pageup",
        "printscreen",
        "scrolllock",
        "arrowdown",
        "arrowleft",
        "arrowright",
        "arrowup",
        "down",
        "left",
        "right",
        "up",
        "numlock",
        "escape",
        "esc",
        "audiovolumedown",
        "audiovolumeup",
        "audiovolumemute",
        "volumedown",
        "volumeup",
        "volumemute",
        "mediaplay",
        "mediapause",
        "mediaplaypause",
        "mediastop",
        "mediatracknext",
        "mediatrackprev",
        "mediatrackprevious",
    ]
)
_SHORTCUT_KEY = re.compile(
    r"(?:key)?[a-z]|(?:digit)?[0-9]|f(?:[1-9]|1[0-9]|2[0-4])|num(?:pad)?(?:[0-9]|add|plus|decimal|divide|enter|multiply|subtract)"
)
_SHORTCUT_PUNCTUATION = frozenset("`\\[],=-.';/")


def _normalize_hotkey_for_backend(display_hotkey: str) -> str:
    # Frontend records like "Ctrl + Shift + D"; keyboard expects "ctrl+shift+d".
    hotkey = (display_hotkey or "").strip()
    if not hotkey:
        return ""
    parts = [p.strip() for p in hotkey.split("+")]
    mapped: list[str] = []
    for part in parts[:-1]:
        key = part.strip().lower()
        if key in {"control", "ctrl", "commandorcontrol", "commandorctrl", "cmdorctrl", "cmdorcontrol"}:
            mapped.append("ctrl")
        elif key == "shift":
            mapped.append("shift")
        elif key in {"alt", "option"}:
            mapped.append("alt")
        elif key in {"meta", "cmd", "command", "win", "windows", "super"}:
            mapped.append("windows")
        else:
            raise ValueError("Invalid shortcut modifier.")
    main_key = parts[-1].lower()
    if (
        main_key not in _SHORTCUT_NAMES
        and main_key not in _SHORTCUT_PUNCTUATION
        and not _SHORTCUT_KEY.fullmatch(main_key)
    ):
        raise ValueError("Invalid or unsupported shortcut key.")
    mapped.append(main_key)
    return "+".join(mapped)


# Compare the Windows virtual keys registered by global-hotkey 0.8. Keep
# the original key token for persistence and the client's strict readback.
_WINDOWS_KEY_ALIASES = {
    "backquote": "`",
    "backslash": "\\",
    "bracketleft": "[",
    "bracketright": "]",
    "comma": ",",
    "equal": "=",
    "minus": "-",
    "period": ".",
    "quote": "'",
    "semicolon": ";",
    "slash": "/",
    "esc": "escape",
    "mediapause": "pause",
    "pausebreak": "pause",
    "mediatrackprev": "mediatrackprevious",
    "numpadenter": "enter",
    "numpadplus": "numpadadd",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "audiovolumeup": "volumeup",
    "audiovolumedown": "volumedown",
    "audiovolumemute": "volumemute",
}


def _windows_shortcut(value: str) -> tuple[frozenset[str], str] | None:
    if not isinstance(value, str):
        return None
    try:
        normalized = _normalize_hotkey_for_backend(value)
    except ValueError:
        # A malformed legacy binding should not prevent repairing another one.
        return None
    if not normalized:
        return None
    *modifiers, key = normalized.split("+")
    key = key[-1] if re.fullmatch(r"key[a-z]|digit\d", key) else re.sub(r"^num(?!pad|lock)", "numpad", key)
    return frozenset(modifiers), _WINDOWS_KEY_ALIASES.get(key, key)


def validate_shortcut_changes(
    saved: Mapping[str, str], changes: Mapping[str, str], *, enabling_post_processing: bool
) -> None:
    """Check all proposed bindings together so a single PUT may swap shortcuts."""
    if not changes and not enabling_post_processing:
        return
    before = {field: _windows_shortcut(value) for field, value in saved.items()}
    after = {**before, **{field: _windows_shortcut(value) for field, value in changes.items() if value}}
    for left, right, actions in (
        ("hotkey", "postProcessingHotkey", "Dictation and live post-processing"),
        ("hotkey", "meetingHotkey", "Dictation and meetings"),
        ("postProcessingHotkey", "meetingHotkey", "Live post-processing and meetings"),
    ):
        if after[left] is None or after[left] != after[right]:
            continue
        # Permit unrelated edits on profiles that already contain a collision.
        activating = enabling_post_processing and "postProcessingHotkey" in (left, right)
        if activating or before[left] != after[left] or before[right] != after[right]:
            raise ValueError(f"{actions} must use different shortcuts.")


def _hotkey_to_display(hotkey: str) -> str:
    # Backend stores like "ctrl+shift+d"; render like "Ctrl + Shift + D".
    parts = [p.strip() for p in (hotkey or "").split("+") if p.strip()]
    out: list[str] = []
    for p in parts:
        if p == "ctrl":
            out.append("Ctrl")
        elif p == "alt":
            out.append("Alt")
        elif p == "shift":
            out.append("Shift")
        elif p in {"windows", "win"}:
            out.append("Meta")
        else:
            out.append(p.upper() if len(p) == 1 else p)
    return " + ".join(out) if out else ""
