"""Live Mic capture setup that must work before importing Pipecat."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from loguru import logger

from src.audio_devices import resolve_input_microphone_device
from src.config import Config
from src.core.provider_audio_formats import (
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    AudioInputFormat,
    ProviderAudioCapabilityError,
    ProviderAudioRouteKind,
    require_exact_audio_input_format,
    resolve_provider_audio_capabilities,
)
from src.device_monitor import get_device_guard_lock
from src.mic_prewarm import RustAudioPrewarmManager

if TYPE_CHECKING:
    from src.microphone import MicrophoneInput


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


def _resolve_cold_device() -> str:
    """Resolve a missing or invalidated lease without importing the pipeline."""
    device = str(Config.MIC_DEVICE or "default")
    if not Config.FAVORITE_MIC and device.casefold() in {"default", "none"}:
        return "default"
    from src.microphone import sd

    if sd is None:
        raise RuntimeError("Rust audio capture start failed: configured microphone could not be resolved")
    with get_device_guard_lock():
        return resolve_input_microphone_device(
            sd,
            device_name=device,
            favorite_name=Config.FAVORITE_MIC,
            sample_rate=Config.SAMPLE_RATE,
            channels=Config.CHANNELS,
            logger=logger,
        )


def cold_microphone_input(
    manager: RustAudioPrewarmManager,
    *,
    service_name: str,
    execution_route: Mapping[str, Any] | None,
    candidate_enabled: bool | None,
    on_audio_level: Callable[[float], None],
    on_start_marker: Callable[..., None],
) -> MicrophoneInput:
    # Import NumPy and the native frame reader on the worker, only after
    # admission. No Pipecat class or provider object is needed for capture.
    from src.microphone import MicrophoneInput

    device = manager.leased_capture_device_preference(
        sample_rate=Config.SAMPLE_RATE,
        target_channels=Config.CHANNELS,
        block_size=Config.MIC_BLOCK_SIZE,
        wait_for_start=True,
    )

    return MicrophoneInput(
        sample_rate=Config.SAMPLE_RATE,
        channels=Config.CHANNELS,
        block_size=Config.MIC_BLOCK_SIZE,
        device=device or Config.MIC_DEVICE,
        fresh_device_resolver=_resolve_cold_device,
        keep_alive=True,
        prewarm_manager=manager,
        on_audio_level=on_audio_level,
        on_start_marker=on_start_marker,
        capture_audio_preparation=_rust_capture_wav_plan(
            service_name,
            sample_rate=Config.SAMPLE_RATE,
            channels=Config.CHANNELS,
            execution_route=execution_route,
            candidate_enabled=candidate_enabled,
        ),
    )
