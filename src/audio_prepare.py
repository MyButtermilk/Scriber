"""Exact provider-aware preparation for file-backed STT audio.

The source is probed by both container and codec.  Selection then uses the
route/model capability registry, preserves accepted lossy originals, and
prefers MP3 for new batch encodes where supported. Generated artifacts are
created under an explicit work directory and are always cleaned by the async
context manager.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import shutil
import subprocess
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import IO, Any, BinaryIO
from uuid import uuid4

from loguru import logger

from src.core.provider_audio_formats import (
    AZURE_MAI_STRUCTURED_MODELS,
    OPENROUTER_MAI25_MAX_AUDIO_BYTES,
    AudioInputFormat,
    AudioInputSelection,
    AudioSelectionMode,
    ProviderAudioInputCapabilities,
    ProviderAudioRouteKind,
    UnsupportedAudioInputFormat,
    require_exact_audio_input_format,
    resolve_batch_provider_audio_capabilities,
    select_audio_input_format,
)
from src.core.provider_errors import provider_transport_error
from src.runtime.cancellation import to_thread_cancellation_barrier
from src.runtime.capture_time_encoder import temporary_upload_directory
from src.runtime.ffmpeg_commands import (
    classify_ffmpeg_stderr,
    ffprobe_audio_format_args,
    flac_transcode_args,
    mp3_transcode_args,
    ogg_opus_transcode_args,
    wav_pcm_transcode_args,
    webm_opus_transcode_args,
)
from src.runtime.media_tools import require_media_tool
from src.runtime.mp3_frames import mp3_duration_ms
from src.runtime.subprocess_utils import (
    communicate_or_kill_on_cancel,
    hidden_subprocess_kwargs,
)

_PROBE_MAX_BYTES = 64 * 1024
_PROBE_TIMEOUT_SECONDS = 20.0
# Limit the extra content reads to files likely to fit one request.
# 64 MiB covers two hours at our standard 64 kbit/s MP3 bitrate.
_MP3_PROOF_MAX_BYTES = {"openrouter_stt": OPENROUTER_MAI25_MAX_AUDIO_BYTES, "azure_mai": 64 * 1024 * 1024}


class AudioFormatProbeError(ValueError):
    pass


class ProviderAudioPreparationError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ProbedAudioInput:
    audio_format: AudioInputFormat
    container_name: str
    codec_name: str
    sample_rate: int | None
    channels: int | None
    duration_ms: int | None
    byte_length: int
    has_id3_metadata: bool = False
    duration_is_estimate: bool = False


def _mp3_digest(source: Path) -> bytes:
    with source.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


@dataclass(frozen=True, slots=True)
class _VerifiedMp3:
    """A complete format and duration probe bound to this preparation's exact bytes."""

    probe: ProbedAudioInput
    digest: bytes = field(repr=False)

    def verify(self, source: Path) -> ProbedAudioInput:
        if _mp3_digest(source) != self.digest:
            raise ProviderAudioPreparationError("The MP3 contents changed after verification.")
        return self.probe


CAPTURE_TIME_MP3 = "capture_time_ffmpeg_mp3_v1"


@dataclass(frozen=True, slots=True)
class CapturedMp3:
    """One dictation's finished ``mp3_capture_args`` output and its PCM duration."""

    stream: IO[bytes]
    duration_ms: int


@dataclass(frozen=True, slots=True)
class PreparedProviderAudio:
    path: Path
    source_format: AudioInputFormat
    selected_format: AudioInputFormat
    selection_mode: AudioSelectionMode
    implementation: str
    content_type: str
    capability_id: str
    capability_revision: str
    byte_length: int
    generated: bool
    duration_ms: int | None = None
    verified_mtime_ns: int | None = None
    verified_mp3: _VerifiedMp3 | None = field(default=None, repr=False, compare=False)

    def frozen_request_options(self) -> dict[str, Any]:
        return {
            "audioInputFormat": self.selected_format.value,
            "audioSelectionMode": self.selection_mode.value,
            "audioPreparationImplementation": self.implementation,
            "providerAudioCapabilityId": self.capability_id,
            "providerAudioCapabilityRevision": self.capability_revision,
        }


_CONTENT_TYPES: dict[AudioInputFormat, str] = {
    AudioInputFormat.WAV_PCM16: "audio/wav",
    AudioInputFormat.WAV_PCM24: "audio/wav",
    AudioInputFormat.WAV_PCM32: "audio/wav",
    AudioInputFormat.RAW_PCM16: "audio/L16",
    AudioInputFormat.RAW_PCM32_FLOAT: "application/octet-stream",
    AudioInputFormat.MP3: "audio/mpeg",
    AudioInputFormat.FLAC: "audio/flac",
    AudioInputFormat.AAC: "audio/aac",
    AudioInputFormat.AIFF_PCM: "audio/aiff",
    AudioInputFormat.M4A_AAC: "audio/mp4",
    AudioInputFormat.M4A_ALAC: "audio/mp4",
    AudioInputFormat.OGG_VORBIS: "audio/ogg",
    AudioInputFormat.OGG_OPUS: "audio/ogg; codecs=opus",
    AudioInputFormat.WEBM_OPUS: "audio/webm; codecs=opus",
    AudioInputFormat.WEBM_VORBIS: "audio/webm; codecs=vorbis",
    AudioInputFormat.MP4_AUDIO: "audio/mp4",
    AudioInputFormat.MULAW: "audio/basic",
    AudioInputFormat.ALAW: "audio/basic",
    AudioInputFormat.AMR_NB: "audio/amr",
    AudioInputFormat.AMR_WB: "audio/amr-wb",
    AudioInputFormat.SPEEX: "audio/speex",
    AudioInputFormat.G729: "audio/G729",
}

_GENERATED_SUFFIXES: dict[AudioInputFormat, str] = {
    AudioInputFormat.WAV_PCM16: ".wav",
    AudioInputFormat.MP3: ".mp3",
    AudioInputFormat.FLAC: ".flac",
    AudioInputFormat.OGG_OPUS: ".ogg",
    AudioInputFormat.WEBM_OPUS: ".webm",
}

_GENERATED_IMPLEMENTATIONS: dict[AudioInputFormat, str] = {
    AudioInputFormat.WAV_PCM16: "ffmpeg_wav_pcm16_control",
    AudioInputFormat.MP3: "current_ffmpeg_mp3_fallback",
    AudioInputFormat.FLAC: "ffmpeg_flac_fast_control",
    AudioInputFormat.OGG_OPUS: "ogg_opus_libopus_ffmpeg_control",
    AudioInputFormat.WEBM_OPUS: "webm_opus_verified_ffmpeg",
}


def audio_preparation_implementation(
    selection: AudioInputSelection,
) -> str:
    """Return the bounded implementation identity frozen into job evidence."""

    if selection.mode == AudioSelectionMode.ORIGINAL_PASSTHROUGH:
        return "original_passthrough"
    if selection.mode == AudioSelectionMode.AUDIO_ONLY_REMUX:
        return "ffmpeg_mp3_audio_only_remux"
    implementation = _GENERATED_IMPLEMENTATIONS.get(selection.audio_format, "")
    if not implementation:
        raise ProviderAudioPreparationError("Selected provider format has no promoted local implementation.")
    return implementation


def _first_mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, list) or not value or not isinstance(value[0], Mapping):
        raise AudioFormatProbeError("Audio probe did not return an audio stream.")
    return value[0]


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(value)
    except TypeError, ValueError:
        return None
    return parsed if parsed > 0 else None


def _format_from_probe_payload(
    payload: Mapping[str, Any],
    *,
    suffix: str,
) -> tuple[AudioInputFormat, str, str]:
    stream = _first_mapping(payload.get("streams"))
    format_info = payload.get("format")
    if not isinstance(format_info, Mapping):
        format_info = {}
    codec = str(stream.get("codec_name") or "").strip().lower()
    container = str(format_info.get("format_name") or "").strip().lower()
    containers = {item.strip() for item in container.split(",") if item.strip()}
    suffix = suffix.strip().lower()

    claimed_container_groups = {
        ".wav": {"wav"},
        ".wave": {"wav"},
        ".mp3": {"mp3"},
        ".flac": {"flac"},
        ".aac": {"aac"},
        ".aif": {"aiff"},
        ".aiff": {"aiff"},
        ".ogg": {"ogg"},
        ".oga": {"ogg"},
        ".webm": {"webm"},
        ".m4a": {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"},
        ".mp4": {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"},
    }
    claimed_containers = claimed_container_groups.get(suffix)
    if claimed_containers is not None and not containers & claimed_containers:
        raise AudioFormatProbeError("Audio filename container does not match the probed container.")

    if codec == "pcm_s16le" and "wav" in containers:
        return AudioInputFormat.WAV_PCM16, container, codec
    if codec in {"pcm_s24le", "pcm_s24be"} and "wav" in containers:
        return AudioInputFormat.WAV_PCM24, container, codec
    if codec in {"pcm_s32le", "pcm_s32be"} and "wav" in containers:
        return AudioInputFormat.WAV_PCM32, container, codec
    if codec == "pcm_f32le" and "wav" in containers:
        return AudioInputFormat.WAV_PCM32_FLOAT, container, codec
    if codec == "mp3" and "mp3" in containers:
        return AudioInputFormat.MP3, container, codec
    if codec == "flac" and "flac" in containers:
        return AudioInputFormat.FLAC, container, codec
    if codec == "aac" and "aac" in containers:
        return AudioInputFormat.AAC, container, codec
    iso_media_containers = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2"}
    if codec == "aac" and containers & iso_media_containers:
        return (AudioInputFormat.M4A_AAC if suffix == ".m4a" else AudioInputFormat.MP4_AUDIO), container, codec
    if codec == "alac" and containers & iso_media_containers:
        return AudioInputFormat.M4A_ALAC, container, codec
    if codec.startswith("pcm_") and "aiff" in containers:
        return AudioInputFormat.AIFF_PCM, container, codec
    if "ogg" in containers:
        if codec == "opus":
            return AudioInputFormat.OGG_OPUS, container, codec
        if codec == "vorbis":
            return AudioInputFormat.OGG_VORBIS, container, codec
        raise AudioFormatProbeError("OGG container uses an unverified codec for this STT route.")
    if "webm" in containers:
        if codec == "opus":
            return AudioInputFormat.WEBM_OPUS, container, codec
        if codec == "vorbis":
            return AudioInputFormat.WEBM_VORBIS, container, codec
        raise AudioFormatProbeError("WebM container uses an unverified codec for this STT route.")
    raise AudioFormatProbeError("Audio container/codec pair is not recognized as an exact input format.")


def probe_audio_input_file(
    path: str | Path,
    *,
    ffprobe: str | None = None,
) -> ProbedAudioInput:
    probe = probe_audio_format(path, ffprobe=ffprobe)
    if not probe.duration_is_estimate:
        return probe
    try:
        duration_ms = mp3_duration_ms(Path(path), timeout=_PROBE_TIMEOUT_SECONDS)
    except OSError, subprocess.SubprocessError, RuntimeError, ValueError:
        raise AudioFormatProbeError("Could not verify the MP3 duration.") from None
    return replace(probe, duration_ms=duration_ms, duration_is_estimate=False)


def probe_audio_format(
    path: str | Path,
    *,
    ffprobe: str | None = None,
) -> ProbedAudioInput:
    """Check the container and codec. Use probe_audio_input_file for verified MP3 duration."""
    source = Path(path)
    if not source.is_file():
        raise AudioFormatProbeError("Audio source is not a file.")
    tool = ffprobe or require_media_tool("ffprobe")
    try:
        result = subprocess.run(
            ffprobe_audio_format_args(tool, source),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=_PROBE_TIMEOUT_SECONDS,
            **hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioFormatProbeError("Audio format probe could not run.") from exc
    if result.returncode != 0:
        raise AudioFormatProbeError("Audio format probe rejected the source file.")
    if len(result.stdout) > _PROBE_MAX_BYTES:
        raise AudioFormatProbeError("Audio format probe response is too large.")
    try:
        payload = json.loads(result.stdout.decode("utf-8", errors="strict"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise AudioFormatProbeError("Audio format probe returned invalid JSON.") from exc
    if not isinstance(payload, Mapping):
        raise AudioFormatProbeError("Audio format probe returned an invalid object.")
    audio_format, container, codec = _format_from_probe_payload(
        payload,
        suffix=source.suffix,
    )
    if audio_format == AudioInputFormat.MP3 and source.suffix.lower() == ".mp3":
        frames = payload.get("frames")
        if not isinstance(frames, list) or not any(
            isinstance(frame, Mapping) and _positive_int(frame.get("nb_samples")) for frame in frames
        ):
            raise AudioFormatProbeError("Could not decode audio at the start of this MP3.")
    stream = _first_mapping(payload.get("streams"))
    format_info = payload.get("format")
    duration_ms: int | None = None
    if isinstance(format_info, Mapping):
        try:
            duration = float(format_info.get("duration") or 0)
        except TypeError, ValueError:
            duration = 0.0
        if math.isfinite(duration) and duration > 0:
            duration_ms = max(1, round(duration * 1000))
    with source.open("rb") as header:
        has_id3_metadata = audio_format == AudioInputFormat.MP3 and header.read(3) == b"ID3"
    return ProbedAudioInput(
        audio_format=audio_format,
        container_name=container[:96],
        codec_name=codec[:48],
        sample_rate=_positive_int(stream.get("sample_rate")),
        channels=_positive_int(stream.get("channels")),
        duration_ms=duration_ms,
        byte_length=source.stat().st_size,
        has_id3_metadata=has_id3_metadata,
        # Without a valid frame-count tag FFprobe estimates MP3 format.duration
        # from the leading bitrate. It cannot establish the last packet.
        duration_is_estimate=audio_format == AudioInputFormat.MP3,
    )


def resolve_provider_audio_selection(
    *,
    provider: str,
    model: str,
    probe: ProbedAudioInput,
    custom_endpoint: bool = False,
    max_bytes: int | None = None,
) -> tuple[ProviderAudioInputCapabilities, AudioInputSelection]:
    capability = resolve_batch_provider_audio_capabilities(
        provider,
        model,
        custom_endpoint=custom_endpoint,
    )
    effective_limit = (
        min(value for value in (capability.max_upload_bytes, max_bytes) if isinstance(value, int) and value > 0)
        if any(isinstance(value, int) and value > 0 for value in (capability.max_upload_bytes, max_bytes))
        else None
    )
    original = probe.audio_format if effective_limit is None or probe.byte_length <= effective_limit else None
    if provider in {"meta_stt", "meta_stt_async"}:
        if probe.duration_ms is not None and probe.duration_ms > 600_000:
            raise ProviderAudioPreparationError("Meta STT recordings must not exceed 10 minutes.")
        if probe.channels != 1 or probe.sample_rate not in (16_000, 24_000):
            original = None
    selection = select_audio_input_format(
        capability,
        route_kind=ProviderAudioRouteKind.BATCH,
        original_format=original,
    )
    if (
        provider == "azure_mai"
        and model.casefold() in AZURE_MAI_STRUCTURED_MODELS
        and selection.mode == AudioSelectionMode.ORIGINAL_PASSTHROUGH
        and probe.audio_format == AudioInputFormat.MP3
        and probe.has_id3_metadata
    ):
        # MAI can reject otherwise valid podcast MP3s with ID3/cover data as
        # invalid_audio. Copy only the audio packets before the first upload;
        # never replay a paid request or recompress the source to repair this.
        selection = replace(selection, mode=AudioSelectionMode.AUDIO_ONLY_REMUX)
    return capability, selection


def _generated_command(
    *,
    ffmpeg: str,
    source: Path,
    target: Path,
    audio_format: AudioInputFormat,
) -> list[str]:
    if audio_format == AudioInputFormat.WAV_PCM16:
        return wav_pcm_transcode_args(ffmpeg, source, target)
    if audio_format == AudioInputFormat.MP3:
        return mp3_transcode_args(ffmpeg, source, target)
    if audio_format == AudioInputFormat.FLAC:
        return flac_transcode_args(ffmpeg, source, target)
    if audio_format == AudioInputFormat.OGG_OPUS:
        return ogg_opus_transcode_args(ffmpeg, source, target)
    if audio_format == AudioInputFormat.WEBM_OPUS:
        return webm_opus_transcode_args(ffmpeg, source, target)
    raise UnsupportedAudioInputFormat("Selected provider format has no promoted local preparation implementation.")


async def _run_generated_preparation(command: list[str], target: Path) -> None:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_subprocess_kwargs(),
    )
    _stdout, stderr = await communicate_or_kill_on_cancel(
        process,
        max_stdout_bytes=64 * 1024,
        max_stderr_bytes=1024 * 1024,
    )
    if process.returncode != 0:
        detail = classify_ffmpeg_stderr(stderr.decode("utf-8", errors="replace") if stderr else "")
        raise ProviderAudioPreparationError(detail or "Provider audio preparation failed.")
    if not target.is_file() or target.stat().st_size <= 0:
        raise ProviderAudioPreparationError("Provider audio preparation did not create an artifact.")


def _probe_upload(path: Path, provider: str, byte_length: int) -> tuple[ProbedAudioInput, _VerifiedMp3 | None]:
    if path.suffix.lower() != ".mp3" or not 0 < byte_length <= _MP3_PROOF_MAX_BYTES.get(provider, 0):
        return probe_audio_input_file(path), None
    # Bind both sides of the actual decoder and frame checks. An unchanged
    # path, length and modification time alone cannot authorize reuse.
    digest = _mp3_digest(path)
    probe = probe_audio_input_file(path)
    if probe.audio_format != AudioInputFormat.MP3 or probe.duration_is_estimate or not probe.duration_ms:
        return probe, None
    verified = _VerifiedMp3(probe, digest)
    return verified.verify(path), verified


@asynccontextmanager
async def prepare_provider_audio_file(
    source_path: str | Path,
    *,
    provider: str,
    model: str,
    work_dir: str | Path | None = None,
    custom_endpoint: bool = False,
    max_bytes: int | None = None,
    frozen_selection: AudioInputSelection | None = None,
) -> AsyncIterator[PreparedProviderAudio]:
    """Yield one exact, verified representation and clean generated output."""

    source = Path(source_path)
    source_stat = source.stat()
    probe, verified_mp3 = await to_thread_cancellation_barrier(_probe_upload, source, provider, source_stat.st_size)
    output_stat = source.stat()
    if (source_stat.st_size, source_stat.st_mtime_ns) != (
        output_stat.st_size,
        output_stat.st_mtime_ns,
    ) or probe.byte_length != output_stat.st_size:
        raise ProviderAudioPreparationError("Audio source changed during format verification.")
    capability, selected = resolve_provider_audio_selection(
        provider=provider,
        model=model,
        probe=probe,
        custom_endpoint=custom_endpoint,
        max_bytes=max_bytes,
    )
    if frozen_selection is not None:
        if (
            frozen_selection.capability_id != capability.capability_id
            or frozen_selection.capability_revision != capability.revision
        ):
            raise ProviderAudioPreparationError("Frozen provider audio capability no longer matches the route.")
        require_exact_audio_input_format(
            capability,
            frozen_selection.audio_format,
            route_kind=ProviderAudioRouteKind.BATCH,
        )
        if (
            frozen_selection.mode == AudioSelectionMode.ORIGINAL_PASSTHROUGH
            and frozen_selection.audio_format != probe.audio_format
        ):
            raise ProviderAudioPreparationError("Frozen pass-through format does not match the probed source.")
        if (
            provider in {"meta_stt", "meta_stt_async"}
            and frozen_selection.mode == AudioSelectionMode.ORIGINAL_PASSTHROUGH
            and (probe.channels != 1 or probe.sample_rate not in (16_000, 24_000))
        ):
            raise ProviderAudioPreparationError("Frozen Meta WAV must be mono PCM16 at 16 or 24 kHz.")
        selected = frozen_selection

    if selected.mode == AudioSelectionMode.AUDIO_ONLY_REMUX and (
        provider != "azure_mai"
        or model.casefold() not in AZURE_MAI_STRUCTURED_MODELS
        or probe.audio_format != AudioInputFormat.MP3
    ):
        raise ProviderAudioPreparationError("Audio-only remux requires a supported Azure MAI MP3 route.")

    generated = selected.mode != AudioSelectionMode.ORIGINAL_PASSTHROUGH
    generated_path: Path | None = None
    output_path = source
    output_probe = probe
    implementation = audio_preparation_implementation(selected)
    try:
        if generated:
            suffix = _GENERATED_SUFFIXES.get(selected.audio_format)
            if not suffix or not implementation:
                raise ProviderAudioPreparationError("Selected provider format has no promoted local implementation.")
            destination = Path(work_dir) if work_dir is not None else source.parent
            destination = destination.resolve()
            destination.mkdir(parents=True, exist_ok=True)
            generated_path = destination / f"provider-audio-{uuid4().hex}{suffix}"
            if selected.mode == AudioSelectionMode.AUDIO_ONLY_REMUX:
                command = [
                    require_media_tool("ffmpeg"),
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(source),
                    "-map",
                    "0:a:0",
                    "-c:a",
                    "copy",
                    "-map_metadata",
                    "-1",
                    "-id3v2_version",
                    "0",
                    "-write_id3v1",
                    "0",
                    str(generated_path),
                ]
            else:
                command = _generated_command(
                    ffmpeg=require_media_tool("ffmpeg"),
                    source=source,
                    target=generated_path,
                    audio_format=selected.audio_format,
                )
            await _run_generated_preparation(command, generated_path)
            generated_stat = generated_path.stat()
            # On Windows the decoder or frame index may still hold the
            # generated file open. Finish the check before unlink on cancel.
            generated_probe, verified_mp3 = await to_thread_cancellation_barrier(
                _probe_upload, generated_path, provider, generated_stat.st_size
            )
            output_stat = generated_path.stat()
            if (generated_stat.st_size, generated_stat.st_mtime_ns) != (
                output_stat.st_size,
                output_stat.st_mtime_ns,
            ) or generated_probe.byte_length != output_stat.st_size:
                raise ProviderAudioPreparationError("Generated provider audio changed during format verification.")
            if generated_probe.audio_format != selected.audio_format:
                raise ProviderAudioPreparationError(
                    "Generated provider audio failed exact container/codec verification."
                )
            output_path = generated_path
            output_probe = generated_probe

        current_stat = output_path.stat()
        if (current_stat.st_size, current_stat.st_mtime_ns) != (output_stat.st_size, output_stat.st_mtime_ns):
            raise ProviderAudioPreparationError("Prepared provider audio changed after format verification.")
        byte_length = current_stat.st_size
        effective_limit = (
            min(value for value in (capability.max_upload_bytes, max_bytes) if isinstance(value, int) and value > 0)
            if any(isinstance(value, int) and value > 0 for value in (capability.max_upload_bytes, max_bytes))
            else None
        )
        if effective_limit is not None and byte_length > effective_limit:
            if provider == "openrouter_stt":
                raise provider_transport_error(
                    provider, "audio_preparation", code="audio_limit_exceeded", retryable=False
                )
            raise ProviderAudioPreparationError("Prepared provider audio exceeds the verified upload limit.")
        yield PreparedProviderAudio(
            path=output_path,
            source_format=probe.audio_format,
            selected_format=selected.audio_format,
            selection_mode=selected.mode,
            implementation=implementation,
            content_type=_CONTENT_TYPES[selected.audio_format],
            capability_id=selected.capability_id,
            capability_revision=selected.capability_revision,
            byte_length=byte_length,
            generated=generated,
            duration_ms=output_probe.duration_ms,
            verified_mtime_ns=output_stat.st_mtime_ns,
            verified_mp3=verified_mp3,
        )
    finally:
        if generated_path is not None:
            generated_path.unlink(missing_ok=True)


# ``mp3_capture_args`` encodes at a constant 64 kbit/s, which is 8 bytes per ms.
_CAPTURED_MP3_MIN_BYTES_PER_MS = 7


def _starts_like_mp3(header: bytes) -> bool:
    """Recognize FFmpeg's ID3v2 tag followed by an MPEG Layer III frame."""
    if len(header) < 10 or header[:3] != b"ID3":
        return False
    size = 0
    for byte in header[6:10]:
        size = size << 7 | byte & 0x7F
    frame = header[10 + size : 12 + size]
    return len(frame) == 2 and frame[0] == 0xFF and frame[1] & 0xE6 == 0xE2


def _captured_provider_audio(
    captured: CapturedMp3, target: Path, *, provider: str, model: str
) -> PreparedProviderAudio | None:
    """Store a capture-time MP3 where the same policy would have encoded one after stop."""
    capability = resolve_batch_provider_audio_capabilities(provider, model)
    selected = select_audio_input_format(
        capability, route_kind=ProviderAudioRouteKind.BATCH, original_format=AudioInputFormat.WAV_PCM16
    )
    if selected.mode != AudioSelectionMode.GENERATED or selected.audio_format != AudioInputFormat.MP3:
        return None
    try:
        captured.stream.seek(0)
        if not _starts_like_mp3(captured.stream.read(4096)):
            return None
        captured.stream.seek(0)
        with target.open("wb") as copy:
            shutil.copyfileobj(captured.stream, copy, length=1024 * 1024)
        stored = target.stat()
    except OSError as exc:
        logger.warning("Capture-time MP3 is unreadable ({}); encoding after stop", type(exc).__name__)
        return None
    if stored.st_size < captured.duration_ms * _CAPTURED_MP3_MIN_BYTES_PER_MS:
        return None
    if capability.max_upload_bytes and stored.st_size > capability.max_upload_bytes:
        return None
    return PreparedProviderAudio(
        path=target,
        source_format=AudioInputFormat.WAV_PCM16,
        selected_format=selected.audio_format,
        selection_mode=selected.mode,
        implementation=CAPTURE_TIME_MP3,
        content_type=_CONTENT_TYPES[selected.audio_format],
        capability_id=selected.capability_id,
        capability_revision=selected.capability_revision,
        byte_length=stored.st_size,
        generated=True,
        duration_ms=captured.duration_ms,
        verified_mtime_ns=stored.st_mtime_ns,
    )


@asynccontextmanager
async def prepare_provider_wav_stream(
    wav_source: IO[bytes],
    *,
    provider: str,
    model: str,
    captured_mp3: CapturedMp3 | None = None,
) -> AsyncIterator[tuple[BinaryIO, PreparedProviderAudio]]:
    """Borrow a live WAV spool and scope its verified upload representation.

    ``captured_mp3`` is the same recording, already encoded by ``mp3_capture_args``.
    """

    with temporary_upload_directory() as directory:
        if captured_mp3 is not None:
            captured = await to_thread_cancellation_barrier(
                _captured_provider_audio,
                captured_mp3,
                Path(directory) / "capture.mp3",
                provider=provider,
                model=model,
            )
            captured_source: BinaryIO | None = None
            if captured is not None:
                try:
                    captured_source = captured.path.open("rb")
                except OSError as exc:
                    logger.warning("Capture-time MP3 cannot be opened ({}); encoding after stop", type(exc).__name__)
            if captured is not None and captured_source is not None:
                try:
                    yield captured_source, captured
                finally:
                    # The provider may have answered already.
                    with contextlib.suppress(OSError):
                        captured_source.close()
                return
        source_path = Path(directory) / "capture.wav"

        def copy_capture() -> None:
            wav_source.seek(0)
            with source_path.open("wb") as target:
                shutil.copyfileobj(wav_source, target, length=1024 * 1024)

        # Cancellation must not delete the destination or close the borrowed
        # source while the copying thread still owns either stream.
        await to_thread_cancellation_barrier(copy_capture)
        async with prepare_provider_audio_file(source_path, provider=provider, model=model) as prepared:
            with prepared.path.open("rb") as audio_source:
                yield audio_source, prepared


__all__ = [
    "CAPTURE_TIME_MP3",
    "AudioFormatProbeError",
    "CapturedMp3",
    "PreparedProviderAudio",
    "ProbedAudioInput",
    "ProviderAudioPreparationError",
    "audio_preparation_implementation",
    "prepare_provider_audio_file",
    "prepare_provider_wav_stream",
    "probe_audio_input_file",
    "resolve_provider_audio_selection",
]
