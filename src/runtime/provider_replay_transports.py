"""Local deterministic provider replay transports and mock WebSocket servers."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import struct
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from src.core.provider_audio_formats import SPEECHMATICS_BATCH_DEFAULT_BASE_URL
from src.runtime.ffmpeg_commands import mp3_encode_pcm_pipe_args
from src.runtime.media_tools import require_media_tool
from src.runtime.subprocess_utils import hidden_subprocess_kwargs, read_stream_limited

PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS = 600_000
PROVIDER_REPLAY_AZURE_REGION = "northeurope"
_AZURE_REPLAY_INPUT_SAMPLE_RATE = 48_000
_AZURE_REPLAY_OUTPUT_SAMPLE_RATE = 16_000
_AZURE_REPLAY_REFERENCE_CACHE_MAX_BYTES = 48 * 1024 * 1024
_AZURE_REPLAY_REFERENCE_CACHE: dict[tuple[str, int, str, int], bytes] = {}
_AZURE_REPLAY_REFERENCE_CACHE_BYTES = 0
_AZURE_REPLAY_REFERENCE_CACHE_LOCK = threading.Lock()
_AZURE_REPLAY_URL = (
    f"https://{PROVIDER_REPLAY_AZURE_REGION}.api.cognitive.microsoft.com/"
    "speechtotext/transcriptions:transcribe?api-version=2025-10-15"
)
_AZURE_REPLAY_DEFINITION = {
    "enhancedMode": {
        "enabled": True,
        "model": "MAI-Transcribe-2.5",
        "modelOptions": {"transcribeStyle": "clean"},
    },
    "locales": ["en-US"],
}
PROVIDER_REPLAY_FIXTURE_PCM_PATH_ENV = "SCRIBER_RUST_AUDIO_SYNTHETIC_MIC_PCM_S16LE_48000_MONO_PATH"

_PROVIDER_REPLAY_TEXT = {
    "microsoft": "Scriber deterministic Microsoft provider replay.",
    "soniox": "Scriber deterministic Soniox provider replay.",
    "speechmatics": "Scriber deterministic Speechmatics provider replay.",
}


def provider_replay_fixture_text(provider: str) -> str:
    try:
        return _PROVIDER_REPLAY_TEXT[provider]
    except KeyError as exc:
        raise ValueError(f"Unsupported replay provider: {provider}") from exc


def create_azure_mai_replay_transport(
    *,
    provider: str = "microsoft",
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
    authoritative_fixture_pcm_path: str | Path,
    capture_block_size_frames: int,
    expected_audio_preparation_implementation: str,
    on_audio_preparation_validated: Callable[[str], None] | None = None,
) -> Callable[..., Any]:
    """Return a deterministic local raw transport for the real MAI parser.

    The transport consumes the MP3 produced by ``AzureMaiTranscribeSTTService``
    and returns a realistic raw provider payload. It never performs network I/O
    and intentionally does not emit the provider-complete marker; that marker
    belongs to the MAI adapter boundary after this await returns.
    """

    duration_ms = int(authoritative_fixture_duration_ms)
    if not 100 <= duration_ms <= PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS:
        raise ValueError("provider replay fixture duration is out of bounds")
    expected_fixture_pcm_sha256 = str(expected_fixture_pcm_sha256 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_fixture_pcm_sha256):
        raise ValueError("provider replay fixture PCM digest is invalid")
    raw_fixture_pcm_path = str(authoritative_fixture_pcm_path or "").strip()
    if not raw_fixture_pcm_path:
        raise ValueError("provider replay fixture PCM path is missing")
    fixture_pcm_path = Path(raw_fixture_pcm_path)
    capture_block_size = _provider_replay_capture_block_size_frames(capture_block_size_frames)
    expected_audio_preparation_implementation = str(expected_audio_preparation_implementation or "").strip()
    if expected_audio_preparation_implementation not in {
        "post_stop_ffmpeg_mp3_v1",
        "capture_time_ffmpeg_mp3_v1",
    }:
        raise ValueError("provider replay MAI preparation is invalid")

    text = provider_replay_fixture_text(provider)
    raw_payload = json.dumps(
        {
            "combinedPhrases": [{"text": text}],
            "phrases": [
                {
                    "text": text,
                    "locale": "en-US",
                    "confidence": 1.0,
                }
            ],
        },
        separators=(",", ":"),
    )
    used = False

    async def _transport(
        *,
        session: Any,
        url: str,
        audio_source: bytes | BinaryIO,
        filename: str,
        content_type: str,
        definition: dict[str, Any],
        speech_key: str,
        timeout_secs: float,
        audio_preparation_implementation: str | None = None,
    ) -> tuple[int, str]:
        nonlocal used
        if used:
            raise RuntimeError("provider replay MAI transport is one-shot")
        used = True
        del session
        if url != _AZURE_REPLAY_URL:
            raise RuntimeError("provider replay MAI adapter URL mismatch")
        if speech_key != "local-replay":
            raise RuntimeError("provider replay MAI credential sentinel mismatch")
        if filename != "audio.mp3" or content_type != "audio/mpeg":
            raise RuntimeError("provider replay MAI audio contract mismatch")
        if definition != _AZURE_REPLAY_DEFINITION:
            raise RuntimeError("provider replay MAI definition mismatch")
        if not isinstance(timeout_secs, (int, float)) or timeout_secs <= 0:
            raise RuntimeError("provider replay MAI timeout is invalid")
        if audio_preparation_implementation != expected_audio_preparation_implementation:
            raise RuntimeError("provider replay MAI audio preparation mismatch")
        fixture_pcm = await asyncio.to_thread(
            _load_authoritative_azure_replay_pcm,
            fixture_pcm_path,
            authoritative_fixture_duration_ms=duration_ms,
            expected_fixture_pcm_sha256=expected_fixture_pcm_sha256,
        )
        padded_duration_ms = duration_ms + _azure_replay_block_tail_duration_ms(
            duration_ms,
            capture_block_size,
        )
        maximum_mp3_bytes = max(
            256 * 1024,
            int((padded_duration_ms / 1000.0) * 32 * 1024) + 64 * 1024,
        )
        audio = await asyncio.to_thread(
            _read_azure_replay_mp3_fully,
            audio_source,
            maximum_bytes=maximum_mp3_bytes,
        )
        ffmpeg = await asyncio.to_thread(require_media_tool, "ffmpeg")
        await _validate_azure_replay_mp3(
            ffmpeg,
            audio,
            fixture_pcm=fixture_pcm,
            authoritative_fixture_duration_ms=duration_ms,
            expected_fixture_pcm_sha256=expected_fixture_pcm_sha256,
            capture_block_size_frames=capture_block_size,
            maximum_mp3_bytes=maximum_mp3_bytes,
        )
        if on_audio_preparation_validated is not None:
            on_audio_preparation_validated(audio_preparation_implementation)
        return 200, raw_payload

    return _transport


def _load_authoritative_azure_replay_pcm(
    path: Path,
    *,
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
) -> bytes:
    expected_frames = _AZURE_REPLAY_INPUT_SAMPLE_RATE * authoritative_fixture_duration_ms // 1000
    expected_bytes = expected_frames * 2
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != expected_bytes:
            raise RuntimeError("provider replay MAI fixture PCM length mismatch")
        with path.open("rb") as source:
            payload = source.read(expected_bytes + 1)
    except RuntimeError:
        raise
    except OSError as exc:
        raise RuntimeError("provider replay MAI fixture PCM is unavailable") from exc
    if len(payload) != expected_bytes:
        raise RuntimeError("provider replay MAI fixture PCM length mismatch")
    if not hmac.compare_digest(
        hashlib.sha256(payload).hexdigest(),
        expected_fixture_pcm_sha256,
    ):
        raise RuntimeError("provider replay MAI fixture PCM digest mismatch")
    return payload


def _provider_replay_capture_block_size_frames(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("provider replay capture block size is invalid")
    try:
        block_size = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("provider replay capture block size is invalid") from exc
    if not 16 <= block_size <= 16_384:
        raise ValueError("provider replay capture block size is out of bounds")
    return block_size


def _azure_replay_block_tail_frames(
    authoritative_fixture_duration_ms: int,
    capture_block_size_frames: int,
) -> int:
    fixture_frames = _AZURE_REPLAY_INPUT_SAMPLE_RATE * int(authoritative_fixture_duration_ms) // 1000
    return (-fixture_frames) % int(capture_block_size_frames)


def _azure_replay_block_tail_duration_ms(
    authoritative_fixture_duration_ms: int,
    capture_block_size_frames: int,
) -> int:
    tail_frames = _azure_replay_block_tail_frames(
        authoritative_fixture_duration_ms,
        capture_block_size_frames,
    )
    return (tail_frames * 1000 + _AZURE_REPLAY_INPUT_SAMPLE_RATE - 1) // _AZURE_REPLAY_INPUT_SAMPLE_RATE


def _read_azure_replay_mp3_fully(
    audio_source: bytes | BinaryIO,
    *,
    maximum_bytes: int,
) -> bytes:
    if isinstance(audio_source, (bytes, bytearray, memoryview)):
        payload = bytes(audio_source)
        if len(payload) > maximum_bytes:
            raise RuntimeError("provider replay MAI MP3 exceeds the bound")
    else:
        read = getattr(audio_source, "read", None)
        if not callable(read):
            raise RuntimeError("provider replay MAI audio source is invalid")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = read(min(1024 * 1024, maximum_bytes + 1 - total))
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise RuntimeError("provider replay MAI audio read is invalid")
            rendered = bytes(chunk)
            total += len(rendered)
            if total > maximum_bytes:
                raise RuntimeError("provider replay MAI MP3 exceeds the bound")
            chunks.append(rendered)
        payload = b"".join(chunks)
    if not payload:
        raise RuntimeError("provider replay MAI audio is empty")
    return payload


async def _run_azure_replay_ffmpeg_pipe(
    command: list[str],
    input_payload: bytes,
    *,
    maximum_output_bytes: int,
    timeout_seconds: float,
    operation: str,
) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **hidden_subprocess_kwargs(),
        )
    except OSError as exc:
        raise RuntimeError(f"provider replay MAI {operation} could not start") from exc
    if process.stdin is None or process.stdout is None or process.stderr is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise RuntimeError(f"provider replay MAI {operation} pipes are unavailable")

    output = bytearray()

    async def feed_input() -> None:
        assert process.stdin is not None
        for offset in range(0, len(input_payload), 1024 * 1024):
            process.stdin.write(input_payload[offset : offset + 1024 * 1024])
            await process.stdin.drain()
        process.stdin.close()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await process.stdin.wait_closed()

    async def drain_output() -> None:
        assert process.stdout is not None
        while chunk := await process.stdout.read(64 * 1024):
            output.extend(chunk)
            if len(output) > maximum_output_bytes:
                raise RuntimeError(f"provider replay MAI {operation} output exceeds the bound")

    feed_task = asyncio.create_task(feed_input())
    output_task = asyncio.create_task(drain_output())
    stderr_task = asyncio.create_task(read_stream_limited(process.stderr, max_bytes=1024 * 1024))
    wait_task = asyncio.create_task(process.wait())
    tasks = (feed_task, output_task, stderr_task, wait_task)
    try:
        await asyncio.wait_for(
            asyncio.gather(*tasks),
            timeout=max(1.0, min(120.0, float(timeout_seconds))),
        )
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise RuntimeError(f"provider replay MAI {operation} timed out") from exc
    except Exception as exc:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(f"provider replay MAI {operation} failed") from exc
    if process.returncode != 0:
        raise RuntimeError(f"provider replay MAI {operation} failed")
    if not output:
        raise RuntimeError(f"provider replay MAI {operation} output is empty")
    return bytes(output)


def _azure_replay_reference_cache_get(
    key: tuple[str, int, str, int],
) -> bytes | None:
    with _AZURE_REPLAY_REFERENCE_CACHE_LOCK:
        return _AZURE_REPLAY_REFERENCE_CACHE.get(key)


def _azure_replay_reference_cache_put(
    key: tuple[str, int, str, int],
    value: bytes,
) -> None:
    global _AZURE_REPLAY_REFERENCE_CACHE_BYTES
    value_bytes = len(value)
    if value_bytes > _AZURE_REPLAY_REFERENCE_CACHE_MAX_BYTES:
        return
    with _AZURE_REPLAY_REFERENCE_CACHE_LOCK:
        if key in _AZURE_REPLAY_REFERENCE_CACHE:
            return
        if _AZURE_REPLAY_REFERENCE_CACHE_BYTES + value_bytes > _AZURE_REPLAY_REFERENCE_CACHE_MAX_BYTES:
            _AZURE_REPLAY_REFERENCE_CACHE.clear()
            _AZURE_REPLAY_REFERENCE_CACHE_BYTES = 0
        _AZURE_REPLAY_REFERENCE_CACHE[key] = value
        _AZURE_REPLAY_REFERENCE_CACHE_BYTES += value_bytes


async def _validate_azure_replay_mp3(
    ffmpeg: str,
    payload: bytes,
    *,
    fixture_pcm: bytes,
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
    capture_block_size_frames: int,
    maximum_mp3_bytes: int,
) -> None:
    duration_seconds = authoritative_fixture_duration_ms / 1000.0
    timeout_seconds = max(15.0, min(120.0, duration_seconds * 0.25 + 10.0))
    padded_duration_ms = authoritative_fixture_duration_ms + _azure_replay_block_tail_duration_ms(
        authoritative_fixture_duration_ms,
        capture_block_size_frames,
    )
    maximum_decoded_bytes = (int(_AZURE_REPLAY_OUTPUT_SAMPLE_RATE * padded_duration_ms / 1000) + 4096) * 2
    decode_command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "mp3",
        "-i",
        "pipe:0",
        "-vn",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        str(_AZURE_REPLAY_OUTPUT_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    actual_decoded = await _run_azure_replay_ffmpeg_pipe(
        decode_command,
        payload,
        maximum_output_bytes=maximum_decoded_bytes,
        timeout_seconds=timeout_seconds,
        operation="MP3 decode",
    )
    if len(actual_decoded) % 2:
        raise RuntimeError("provider replay MAI decoded PCM is misaligned")

    expected_decoded = await _azure_replay_reference_decode(
        ffmpeg,
        fixture_pcm=fixture_pcm,
        authoritative_fixture_duration_ms=authoritative_fixture_duration_ms,
        expected_fixture_pcm_sha256=expected_fixture_pcm_sha256,
        capture_block_size_frames=capture_block_size_frames,
        maximum_mp3_bytes=maximum_mp3_bytes,
        maximum_decoded_bytes=maximum_decoded_bytes,
        timeout_seconds=timeout_seconds,
        decode_command=decode_command,
        allow_create=False,
    )
    if not hmac.compare_digest(actual_decoded, expected_decoded):
        shared_bytes = min(len(actual_decoded), len(expected_decoded))
        first_different_byte = next(
            (index for index in range(shared_bytes) if actual_decoded[index] != expected_decoded[index]),
            shared_bytes,
        )
        # This branch is reachable only behind the private, frozen-runtime
        # provider-replay gate and only for its generated synthetic fixture.
        # Retain bounded digests and shape information so an installed replay
        # failure can distinguish truncation from an encoder regression without
        # persisting or logging audio bytes.
        raise RuntimeError(
            "provider replay MAI decoded fixture mismatch "
            f"(actualBytes={len(actual_decoded)}, "
            f"expectedBytes={len(expected_decoded)}, "
            f"firstDifferentByte={first_different_byte}, "
            f"actualSha256={hashlib.sha256(actual_decoded).hexdigest()}, "
            f"expectedSha256={hashlib.sha256(expected_decoded).hexdigest()})"
        )


async def _azure_replay_reference_decode(
    ffmpeg: str,
    *,
    fixture_pcm: bytes,
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
    capture_block_size_frames: int,
    maximum_mp3_bytes: int,
    maximum_decoded_bytes: int,
    timeout_seconds: float,
    decode_command: list[str],
    allow_create: bool,
) -> bytes:
    cache_key = (
        str(Path(ffmpeg).resolve()).casefold(),
        authoritative_fixture_duration_ms,
        expected_fixture_pcm_sha256,
        capture_block_size_frames,
    )
    references = _azure_replay_reference_cache_get(cache_key)
    if references is None and not allow_create:
        raise RuntimeError("provider replay MAI reference is not prewarmed")
    if references is None:
        encode_command = mp3_encode_pcm_pipe_args(
            ffmpeg,
            input_sample_rate=_AZURE_REPLAY_INPUT_SAMPLE_RATE,
            input_channels=1,
            bitrate="64k",
        )
        exact_tail_frames = _azure_replay_block_tail_frames(
            authoritative_fixture_duration_ms,
            capture_block_size_frames,
        )
        exact_mp3 = await _run_azure_replay_ffmpeg_pipe(
            encode_command,
            fixture_pcm + b"\0\0" * exact_tail_frames,
            maximum_output_bytes=maximum_mp3_bytes,
            timeout_seconds=timeout_seconds,
            operation="reference MP3 encode",
        )
        references = await _run_azure_replay_ffmpeg_pipe(
            decode_command,
            exact_mp3,
            maximum_output_bytes=maximum_decoded_bytes,
            timeout_seconds=timeout_seconds,
            operation="reference MP3 decode",
        )
        _azure_replay_reference_cache_put(cache_key, references)
    return references


async def prewarm_azure_mai_replay_validation(
    *,
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
    authoritative_fixture_pcm_path: str | Path,
    capture_block_size_frames: int,
) -> None:
    """Prepare deterministic MP3 references before the measured activation."""

    duration_ms = int(authoritative_fixture_duration_ms)
    if not 100 <= duration_ms <= PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS:
        raise ValueError("provider replay fixture duration is out of bounds")
    expected_sha256 = str(expected_fixture_pcm_sha256 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("provider replay fixture PCM digest is invalid")
    raw_fixture_path = str(authoritative_fixture_pcm_path or "").strip()
    if not raw_fixture_path:
        raise ValueError("provider replay fixture PCM path is missing")
    capture_block_size = _provider_replay_capture_block_size_frames(capture_block_size_frames)
    fixture_pcm = await asyncio.to_thread(
        _load_authoritative_azure_replay_pcm,
        Path(raw_fixture_path),
        authoritative_fixture_duration_ms=duration_ms,
        expected_fixture_pcm_sha256=expected_sha256,
    )
    ffmpeg = await asyncio.to_thread(require_media_tool, "ffmpeg")
    padded_duration_ms = duration_ms + _azure_replay_block_tail_duration_ms(
        duration_ms,
        capture_block_size,
    )
    maximum_mp3_bytes = max(
        256 * 1024,
        int((padded_duration_ms / 1000.0) * 32 * 1024) + 64 * 1024,
    )
    maximum_decoded_bytes = (int(_AZURE_REPLAY_OUTPUT_SAMPLE_RATE * padded_duration_ms / 1000) + 4096) * 2
    timeout_seconds = max(
        15.0,
        min(120.0, (duration_ms / 1000.0) * 0.25 + 10.0),
    )
    decode_command = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "mp3",
        "-i",
        "pipe:0",
        "-vn",
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        str(_AZURE_REPLAY_OUTPUT_SAMPLE_RATE),
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "pipe:1",
    ]
    await _azure_replay_reference_decode(
        ffmpeg,
        fixture_pcm=fixture_pcm,
        authoritative_fixture_duration_ms=duration_ms,
        expected_fixture_pcm_sha256=expected_sha256,
        capture_block_size_frames=capture_block_size,
        maximum_mp3_bytes=maximum_mp3_bytes,
        maximum_decoded_bytes=maximum_decoded_bytes,
        timeout_seconds=timeout_seconds,
        decode_command=decode_command,
        allow_create=True,
    )


def _read_binary_source_fully(
    audio_source: bytes | BinaryIO,
    *,
    maximum_bytes: int = 64 * 1024 * 1024 + 4096,
) -> bytes:
    if isinstance(audio_source, (bytes, bytearray, memoryview)):
        payload = bytes(audio_source)
        if len(payload) > maximum_bytes:
            raise RuntimeError("provider replay Speechmatics WAV exceeds the bound")
        return payload
    read = getattr(audio_source, "read", None)
    if not callable(read):
        raise RuntimeError("provider replay Speechmatics audio source is invalid")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = read(1024 * 1024)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise RuntimeError("provider replay Speechmatics audio read is invalid")
        rendered = bytes(chunk)
        total += len(rendered)
        if total > maximum_bytes:
            raise RuntimeError("provider replay Speechmatics WAV exceeds the bound")
        chunks.append(rendered)
    return b"".join(chunks)


def _validate_speechmatics_replay_wav(
    payload: bytes,
    *,
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
    capture_block_size_frames: int,
) -> None:
    """Validate the complete capture artifact before returning provider JSON."""

    if len(payload) < 44 or payload[:4] != b"RIFF" or payload[8:12] != b"WAVE":
        raise RuntimeError("provider replay Speechmatics WAV header is invalid")
    if struct.unpack_from("<I", payload, 4)[0] + 8 != len(payload):
        raise RuntimeError("provider replay Speechmatics RIFF length is invalid")

    fmt_chunk: bytes | None = None
    data_chunk: bytes | None = None
    position = 12
    while position < len(payload):
        if position + 8 > len(payload):
            raise RuntimeError("provider replay Speechmatics WAV chunk header is truncated")
        chunk_id = payload[position : position + 4]
        chunk_size = struct.unpack_from("<I", payload, position + 4)[0]
        chunk_start = position + 8
        chunk_end = chunk_start + chunk_size
        padded_end = chunk_end + (chunk_size & 1)
        if chunk_end > len(payload) or padded_end > len(payload):
            raise RuntimeError("provider replay Speechmatics WAV chunk is truncated")
        if chunk_id == b"fmt ":
            if fmt_chunk is not None:
                raise RuntimeError("provider replay Speechmatics WAV fmt is duplicated")
            fmt_chunk = payload[chunk_start:chunk_end]
        elif chunk_id == b"data":
            if data_chunk is not None:
                raise RuntimeError("provider replay Speechmatics WAV data is duplicated")
            data_chunk = payload[chunk_start:chunk_end]
        position = padded_end
    if position != len(payload) or fmt_chunk is None or data_chunk is None:
        raise RuntimeError("provider replay Speechmatics WAV chunks are incomplete")
    if len(fmt_chunk) < 16:
        raise RuntimeError("provider replay Speechmatics WAV fmt is truncated")
    audio_format, channels, sample_rate, byte_rate, block_align, bits_per_sample = struct.unpack_from(
        "<HHIIHH", fmt_chunk, 0
    )
    if (
        audio_format != 1
        or channels != 1
        or sample_rate != 48_000
        or byte_rate != 96_000
        or block_align != 2
        or bits_per_sample != 16
    ):
        raise RuntimeError("provider replay Speechmatics PCM contract mismatch")
    if not data_chunk or len(data_chunk) % block_align:
        raise RuntimeError("provider replay Speechmatics PCM payload is invalid")

    fixture_byte_length = int(sample_rate * authoritative_fixture_duration_ms / 1000) * block_align
    fixture_prefix = data_chunk[:fixture_byte_length]
    if len(fixture_prefix) != fixture_byte_length or not hmac.compare_digest(
        hashlib.sha256(fixture_prefix).hexdigest(),
        expected_fixture_pcm_sha256,
    ):
        raise RuntimeError("provider replay Speechmatics fixture prefix mismatch")
    trailing = data_chunk[fixture_byte_length:]
    expected_trailing_frames = (-(fixture_byte_length // block_align)) % capture_block_size_frames
    if len(trailing) != expected_trailing_frames * block_align or any(trailing):
        raise RuntimeError("provider replay Speechmatics fixture tail is invalid")


def _speechmatics_replay_json_v2(text: str, *, duration_ms: int) -> dict[str, Any]:
    words = text.removesuffix(".").split()
    duration_seconds = float(duration_ms) / 1000.0
    word_duration = duration_seconds / max(1, len(words))
    results: list[dict[str, Any]] = []
    for index, word in enumerate(words):
        start_time = round(index * word_duration, 3)
        end_time = round((index + 1) * word_duration, 3)
        results.append(
            {
                "type": "word",
                "start_time": start_time,
                "end_time": end_time,
                "alternatives": [
                    {
                        "content": word,
                        "confidence": 1.0,
                        "language": "en",
                    }
                ],
            }
        )
    results.append(
        {
            "type": "punctuation",
            "start_time": round(duration_seconds, 3),
            "end_time": round(duration_seconds, 3),
            "alternatives": [{"content": ".", "confidence": 1.0, "language": "en"}],
        }
    )
    return {
        "format": "2.9",
        "job": {"id": "scriber-local-provider-replay", "status": "done"},
        "metadata": {
            "created_at": "2026-01-01T00:00:00.000Z",
            "transcription_config": {
                "language": "en",
                "operating_point": "enhanced",
            },
        },
        "results": results,
    }


def create_speechmatics_batch_replay_transport(
    *,
    authoritative_fixture_duration_ms: int,
    expected_fixture_pcm_sha256: str,
    capture_block_size_frames: int,
    expected_audio_preparation_implementation: str,
    on_audio_preparation_validated: Callable[[str], None] | None = None,
) -> Callable[..., Any]:
    """Return a one-shot, network-free transport for the real Batch-v2 adapter."""

    duration_ms = int(authoritative_fixture_duration_ms)
    if not 100 <= duration_ms <= PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS:
        raise ValueError("provider replay fixture duration is out of bounds")
    expected_fixture_pcm_sha256 = str(expected_fixture_pcm_sha256 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected_fixture_pcm_sha256):
        raise ValueError("provider replay fixture PCM digest is invalid")
    capture_block_size = _provider_replay_capture_block_size_frames(capture_block_size_frames)
    expected_audio_preparation_implementation = str(expected_audio_preparation_implementation or "").strip()
    if expected_audio_preparation_implementation not in {
        "python_reserved_wav_header_v1",
        "wav_pcm16_file_v1",
    }:
        raise ValueError("provider replay Speechmatics preparation is invalid")
    response_payload = _speechmatics_replay_json_v2(
        provider_replay_fixture_text("speechmatics"),
        duration_ms=duration_ms,
    )
    used = False

    async def _transport(
        *,
        session: Any,
        base_url: str,
        api_key: str,
        audio_source: bytes | BinaryIO,
        filename: str,
        content_type: str,
        config: dict[str, Any],
        timeout_secs: float,
        poll_interval_secs: float,
        audio_preparation_implementation: str | None = None,
    ) -> dict[str, Any]:
        nonlocal used
        if used:
            raise RuntimeError("provider replay Speechmatics transport is one-shot")
        used = True
        del session
        if str(base_url).rstrip("/") != SPEECHMATICS_BATCH_DEFAULT_BASE_URL.rstrip("/"):
            raise RuntimeError("provider replay Speechmatics endpoint mismatch")
        if api_key != "local-replay":
            raise RuntimeError("provider replay Speechmatics credential sentinel mismatch")
        if filename != "audio.wav" or content_type != "audio/wav":
            raise RuntimeError("provider replay Speechmatics audio contract mismatch")
        if not isinstance(timeout_secs, (int, float)) or timeout_secs <= 0:
            raise RuntimeError("provider replay Speechmatics timeout is invalid")
        if not isinstance(poll_interval_secs, (int, float)) or poll_interval_secs <= 0:
            raise RuntimeError("provider replay Speechmatics poll interval is invalid")
        expected_config = {
            "type": "transcription",
            "transcription_config": {
                "language": "en",
                "operating_point": "enhanced",
            },
        }
        if config != expected_config:
            raise RuntimeError("provider replay Speechmatics config mismatch")
        if audio_preparation_implementation != expected_audio_preparation_implementation:
            raise RuntimeError("provider replay Speechmatics audio preparation mismatch")
        payload = await asyncio.to_thread(_read_binary_source_fully, audio_source)
        await asyncio.to_thread(
            _validate_speechmatics_replay_wav,
            payload,
            authoritative_fixture_duration_ms=duration_ms,
            expected_fixture_pcm_sha256=expected_fixture_pcm_sha256,
            capture_block_size_frames=capture_block_size,
        )
        if on_audio_preparation_validated is not None:
            on_audio_preparation_validated(audio_preparation_implementation)
        return response_payload

    return _transport


class _ObservedSonioxMessages:
    """Transparent receive-boundary observer around the real WebSocket."""

    def __init__(
        self,
        source: Any,
        *,
        final_message_sha256: str,
        on_last_final_token_received: Callable[[], None],
    ) -> None:
        self._iterator = source.__aiter__()
        self._final_message_sha256 = final_message_sha256
        self._callback = on_last_final_token_received
        self._observed = False

    def __aiter__(self) -> _ObservedSonioxMessages:
        return self

    async def __anext__(self) -> Any:
        message = await self._iterator.__anext__()
        raw = message.encode("utf-8") if isinstance(message, str) else bytes(message)
        digest = hashlib.sha256(raw).hexdigest()
        if not self._observed and hmac.compare_digest(
            digest,
            self._final_message_sha256,
        ):
            # This executes in the installed client immediately after the
            # WebSocket yielded the final message and before Pipecat parses it.
            self._callback()
            self._observed = True
        return message


def install_soniox_replay_receive_observer(
    service: Any,
    *,
    final_message_sha256: str,
    on_last_final_token_received: Callable[[], None],
) -> None:
    """Observe a pinned final message without replacing Pipecat's parser."""

    if not re.fullmatch(r"[0-9a-f]{64}", str(final_message_sha256 or "")):
        raise ValueError("provider replay Soniox final message digest is invalid")
    if not callable(on_last_final_token_received):
        raise ValueError("provider replay Soniox receive callback is required")
    original_get_websocket = getattr(service, "_get_websocket", None)
    if not callable(original_get_websocket):
        raise RuntimeError("Soniox replay requires Pipecat's WebSocket service")

    def _observed_websocket() -> _ObservedSonioxMessages:
        return _ObservedSonioxMessages(
            original_get_websocket(),
            final_message_sha256=final_message_sha256,
            on_last_final_token_received=on_last_final_token_received,
        )

    # Keep the real service instance and parser. Only the async receive iterator
    # is decorated, so all provider messages still traverse Pipecat unchanged.
    service._get_websocket = _observed_websocket
    service._scriber_soniox_replay = True


class LocalSonioxReplayServer:
    """One-shot loopback implementation of Soniox's pinned WebSocket protocol."""

    def __init__(self) -> None:
        self.text = provider_replay_fixture_text("soniox")
        self._final_message = self._build_final_message(self.text)
        self.final_message_sha256 = hashlib.sha256(self._final_message.encode("utf-8")).hexdigest()
        self.url: str | None = None
        self._server: Any | None = None
        self._connected = False
        self._closed = False
        self.error_code: str | None = None

    @staticmethod
    def _build_final_message(text: str) -> str:
        tokens: list[dict[str, Any]] = []
        offset_ms = 0
        words = text.split(" ")
        for index, word in enumerate(words):
            rendered = word if index == len(words) - 1 else f"{word} "
            end_ms = offset_ms + 100
            tokens.append(
                {
                    "text": rendered,
                    "is_final": True,
                    "start_ms": offset_ms,
                    "end_ms": end_ms,
                    "speaker": "1",
                    "language": "en",
                }
            )
            offset_ms = end_ms
        tokens.append({"text": "<end>", "is_final": True})
        return json.dumps(
            {"tokens": tokens, "finished": True},
            separators=(",", ":"),
        )

    async def start(self) -> LocalSonioxReplayServer:
        if self._server is not None or self._closed:
            raise RuntimeError("provider replay Soniox server is not startable")
        from websockets.asyncio.server import serve

        self._server = await serve(
            self._handle_connection,
            "127.0.0.1",
            0,
            max_size=1 << 20,
            compression=None,
        )
        sockets = list(getattr(self._server, "sockets", ()) or ())
        if len(sockets) != 1:
            await self.close()
            raise RuntimeError("provider replay Soniox loopback bind failed")
        port = int(sockets[0].getsockname()[1])
        self.url = f"ws://127.0.0.1:{port}/transcribe-websocket"
        return self

    async def _handle_connection(self, websocket: Any) -> None:
        if self._connected:
            await websocket.close(code=1008, reason="one-shot replay")
            return
        self._connected = True
        try:
            if websocket.request.headers.get("Authorization") != "Bearer local-replay":
                raise RuntimeError("provider replay Soniox credential sentinel mismatch")
            raw_config = await asyncio.wait_for(websocket.recv(), timeout=10.0)
            if not isinstance(raw_config, str):
                raise RuntimeError("provider replay Soniox configuration is not JSON")
            config = json.loads(raw_config)
            if not isinstance(config, dict):
                raise RuntimeError("provider replay Soniox configuration is invalid")
            if "api_key" in config:
                raise RuntimeError("provider replay Soniox legacy authentication is forbidden")
            if config.get("model") != "stt-rt-v6":
                raise RuntimeError("provider replay Soniox model mismatch")
            if config.get("audio_format") != "pcm_s16le":
                raise RuntimeError("provider replay Soniox audio format mismatch")

            audio_bytes = 0
            while True:
                message = await asyncio.wait_for(websocket.recv(), timeout=30.0)
                if isinstance(message, (bytes, bytearray, memoryview)):
                    audio_bytes += len(message)
                    continue
                if message == "":
                    break
                if message in {
                    '{"type": "keepalive"}',
                    '{"type": "finalize"}',
                }:
                    continue
                raise RuntimeError("provider replay Soniox client message is invalid")
            if audio_bytes <= 0:
                raise RuntimeError("provider replay Soniox audio is empty")
            await websocket.send(self._final_message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error_code = str(exc)[:160] or type(exc).__name__
            with contextlib.suppress(Exception):
                await websocket.close(code=1011, reason="replay protocol failure")

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()
