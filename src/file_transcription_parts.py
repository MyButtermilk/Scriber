"""Sequential, restart-safe provider work for a bounded MP3 part manifest."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any

from src.core.media_progress import PartProgressCallback
from src.core.provider_audio_formats import AudioInputFormat, AudioSelectionMode
from src.core.provider_errors import ProviderTransportError, provider_transport_error
from src.runtime.cancellation import to_thread_cancellation_barrier

if TYPE_CHECKING:
    from src.audio_prepare import PreparedProviderAudio
    from src.data.transcription_part_store import DurableTranscriptionCheckpoint
    from src.openrouter_audio import OpenRouterAudioPart


def validate_part_result(provider: str, payload: Any) -> None:
    """An explicitly empty transcript is silence; a missing result is not."""
    valid = isinstance(payload, dict) and isinstance(payload.get("text"), str)
    if provider == "azure_mai" and isinstance(payload, dict):
        valid |= any(isinstance(payload.get(alias), str) for alias in ("displayText", "transcription", "transcript"))
        valid |= any(
            isinstance(payload.get(key), list)
            and all(
                isinstance(item, dict)
                and any(isinstance(item.get(alias), str) for alias in ("text", "displayText", "display", "lexical"))
                for item in payload[key]
            )
            for key in ("combinedPhrases", "phrases", "recognizedPhrases")
        )
    if not valid:
        raise provider_transport_error(provider, "transcription_response", code="invalid_response", retryable=False)


def _is_original_mp3(source: Path, expected_bytes: int, prepared: PreparedProviderAudio | None) -> bool:
    if source.suffix.lower() != ".mp3":
        return False
    if prepared is None:
        return True
    return (
        not prepared.generated
        and prepared.selection_mode == AudioSelectionMode.ORIGINAL_PASSTHROUGH
        and prepared.source_format == prepared.selected_format == AudioInputFormat.MP3
        and prepared.byte_length == expected_bytes
        and prepared.path.resolve() == source.resolve()
    )


def _verify_completed_original(source: Path, expected_bytes: int, checkpoint: DurableTranscriptionCheckpoint) -> None:
    from src.data.transcription_part_store import TranscriptionCheckpointMismatch, source_sha256

    def version() -> tuple[int, ...]:
        stat = source.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    before = version()
    if (
        source.resolve() != Path(checkpoint.source_path)
        or before[2] != expected_bytes
        or source_sha256(source) != checkpoint.source_digest
        or version() != before
    ):
        raise TranscriptionCheckpointMismatch("Completed transcription no longer matches the original recording.")


async def transcribe_mp3_parts(
    *,
    source: Path,
    provider: str,
    max_audio_bytes: int,
    request_shape: dict[str, Any],
    transcribe: Callable[[OpenRouterAudioPart], Awaitable[dict[str, Any]]],
    max_duration_ms: int | None = None,
    target_audio_bytes: int | None = None,
    checkpoint: DurableTranscriptionCheckpoint | None = None,
    on_part_progress: PartProgressCallback | None = None,
    request_start_managed: bool = False,
    timeout_secs: float = 900.0,
    prepared_audio: PreparedProviderAudio | None = None,
) -> dict[str, Any]:
    """Persist each paid result before advancing; never publish partial success.

    Persisted in-flight requests are deliberately not retried: synchronous STT
    has no documented idempotent operation for reconciling a lost response.
    """
    from src.openrouter_audio import AudioPartsManifest, mp3_audio_parts, plan_mp3_audio_parts
    from src.transcription_merge import merge_part_transcripts, part_transcript_from_payload

    async with asyncio.timeout(timeout_secs):
        saved = await checkpoint.load_manifest(request_shape=request_shape) if checkpoint else None
        manifest = (
            AudioPartsManifest.from_dict(saved)
            if saved is not None
            else await plan_mp3_audio_parts(
                source,
                max_audio_bytes=max_audio_bytes,
                max_duration_ms=max_duration_ms,
                target_audio_bytes=target_audio_bytes,
                prepared_audio=prepared_audio,
            )
        )
        if checkpoint:
            manifest = AudioPartsManifest.from_dict(
                await checkpoint.bind(manifest=manifest.to_dict(), request_shape=request_shape)
            )
            # A whole original was sent byte-for-byte, even if an old bitrate
            # estimate put its end in the wrong place. Recover a confirmed
            # result only after binding the route, request and exact content.
            # Never authorize an upload or reinterpret a partial plan here.
            if (
                saved is not None
                and manifest.passthrough
                and manifest.max_audio_bytes == max_audio_bytes
                and manifest.max_duration_ms == max_duration_ms
                and _is_original_mp3(source, manifest.source_byte_length, prepared_audio)
            ):
                completed = await checkpoint.lookup(1)
                if completed is not None:
                    await to_thread_cancellation_barrier(
                        _verify_completed_original, source, manifest.source_byte_length, checkpoint
                    )
                    validate_part_result(provider, completed)
                    return {**completed, "_scriberChunkCount": 1}
        transcripts = []
        usage: dict[str, float] = {}
        fallback = False
        measured_seconds = 0.0
        measured_audio_ms = 0

        def report_parts(completed: int, elapsed_audio_ms: int) -> None:
            if on_part_progress is None or len(manifest.parts) <= 1:
                return
            remaining_ms = manifest.duration_ms - elapsed_audio_ms
            eta = None
            if measured_audio_ms and measured_seconds > 0 and remaining_ms > 0:
                eta = math.ceil(measured_seconds * remaining_ms / measured_audio_ms)
            # UI telemetry cannot change the paid request or its checkpoint.
            with suppress(Exception):
                on_part_progress(completed, len(manifest.parts), eta)

        async with mp3_audio_parts(
            source,
            max_audio_bytes=max_audio_bytes,
            max_duration_ms=max_duration_ms,
            manifest=manifest,
            prepared_audio=prepared_audio,
        ) as parts:
            async for part in parts:
                payload = await checkpoint.lookup(part.index) if checkpoint else None
                reused = payload is not None
                if payload is None:
                    if part.index == 1 or measured_audio_ms == 0:
                        report_parts(part.index - 1, part.core_start_ms)
                    if checkpoint and not request_start_managed:
                        await checkpoint.mark_started(part.index)
                    started = monotonic()
                    try:
                        payload = await transcribe(part)
                        validate_part_result(provider, payload)
                    except ProviderTransportError as exc:
                        # A 5xx may hide completed upstream work; only explicit
                        # request rejection can make this part safely resumable.
                        if checkpoint and exc.status in {400, 401, 402, 403, 404, 413, 415, 422, 429}:
                            await checkpoint.mark_rejected(part.index, exc.status)
                        raise
                    if checkpoint:
                        await checkpoint.save_success(part.index, payload)
                    measured_seconds += monotonic() - started
                    measured_audio_ms += part.core_end_ms - part.core_start_ms
                else:
                    validate_part_result(provider, payload)
                if part.count == 1:
                    return {**payload, "_scriberChunkCount": 1}
                if not reused or part.index == part.count:
                    report_parts(part.index, part.core_end_ms)
                transcripts.append(
                    part_transcript_from_payload(
                        provider,
                        index=part.index,
                        start_ms=part.start_ms,
                        end_ms=part.end_ms,
                        core_start_ms=part.core_start_ms,
                        core_end_ms=part.core_end_ms,
                        payload=payload,
                    )
                )
                fallback |= payload.get("_scriberDiarizationFallback") == "diarization_unavailable"
                part_usage = payload.get("usage")
                if isinstance(part_usage, dict):
                    for key, value in part_usage.items():
                        if isinstance(value, (int, float)) and not isinstance(value, bool):
                            usage[key] = usage.get(key, 0) + value
        result = merge_part_transcripts(transcripts).to_dict()
        # Word precision is provider-reported; MP3 packet-copy rebasing has a
        # separately measured frame/encoder-delay tolerance on the source clock.
        result["_scriberMerged"]["audioBoundaryToleranceMs"] = manifest.timestamp_tolerance_ms
        result.update(usage=usage, _scriberChunkCount=len(transcripts))
        if fallback:
            result["_scriberDiarizationFallback"] = "diarization_unavailable"
        return result
