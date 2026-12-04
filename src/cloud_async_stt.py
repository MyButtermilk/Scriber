"""Direct async/batch STT adapters for cloud providers.

These adapters back Scriber's final-only live mode and file/YouTube direct
upload paths when Pipecat only provides the provider's realtime service.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import random
import tempfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, BinaryIO
from uuid import uuid4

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

from src.audio_prepare import prepare_provider_wav_stream
from src.config import Config
from src.core.provider_audio_formats import (
    OPENROUTER_MAI25_MAX_AUDIO_BYTES,
    OPENROUTER_MAI_STRUCTURED_MODELS,
    OPENROUTER_STT_MAX_AUDIO_BYTES,
    OPENROUTER_STT_MAX_REQUEST_BYTES,
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    speechmatics_batch_endpoint_is_custom,
)
from src.core.provider_errors import (
    ProviderTransportError,
    parse_provider_json_response,
    provider_transport_error,
    provider_user_error,
)
from src.gladia_stt import (
    gladia_transcript_payload_to_text,
    transcribe_with_gladia_pre_recorded,
)
from src.runtime.audio_spool import (
    append_pcm_frame,
    close_pcm_spool,
    create_pcm_spool,
)
from src.runtime.audio_spool import (
    pcm_stream_to_wav as _pcm_stream_to_wav,
)
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.env_values import env_float
from src.runtime.http_response import read_response_text_limited

OPENROUTER_STT_URL = "https://openrouter.ai/api/v1/audio/transcriptions"
_OPENROUTER_STT_MAX_ATTEMPTS = 3
_OPENROUTER_STT_RETRY_WINDOW_SECONDS = 5.0
OPENROUTER_MAI_TRANSCRIBE_MODEL = Config.DEFAULT_OPENROUTER_STT_MODEL
_OPENROUTER_MAI25_MODEL = "microsoft/mai-transcribe-2.5"
# Frozen routes retain their exact historical model and request shape.
OPENROUTER_MAI_TRANSCRIBE_MODELS = OPENROUTER_MAI_STRUCTURED_MODELS | {"microsoft/mai-transcribe-1.5"}
_OPENROUTER_AUDIO_FORMAT_BY_SUFFIX = {
    ".flac": "flac",
    ".mp3": "mp3",
    ".wav": "wav",
}
_OPENROUTER_AUDIO_FORMAT_BY_CONTENT_TYPE = {
    "audio/flac": "flac",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}
_OPENROUTER_BASE64_READ_BYTES = 3 * 256 * 1024
_OPENROUTER_JSON_AUDIO_SENTINEL = "__SCRIBER_OPENROUTER_AUDIO_BASE64__"


def provider_language_code(language: Language | str | None) -> str:
    if not language:
        return ""
    raw = str(language.value if isinstance(language, Language) else language).strip().lower()
    if not raw or raw == "auto":
        return ""
    return raw.replace("_", "-").split("-", 1)[0]


_GEMINI_DEFAULT_LANGUAGE_CODES = {
    "de": "de-DE",
    "en": "en-US",
    "es": "es-419",
    "fr": "fr-FR",
    "it": "it-IT",
}


def gemini_language_codes(language: Language | str | None) -> list[str]:
    """Return Gemini Transcribe's BCP-47 language hint, or auto-detect."""
    if not language:
        return []
    raw = str(language.value if isinstance(language, Language) else language).strip().replace("_", "-")
    if not raw or raw.casefold() == "auto":
        return []
    if "-" not in raw:
        mapped = _GEMINI_DEFAULT_LANGUAGE_CODES.get(raw.casefold())
        return [mapped] if mapped else []
    parts = raw.split("-")
    if not all(part.isalnum() for part in parts) or not (2 <= len(parts[0]) <= 3):
        return []
    normalized = [parts[0].lower()]
    normalized.extend(part.upper() if len(part) == 2 else part.title() for part in parts[1:])
    result = "-".join(normalized)
    # Gemini 3.5 Transcribe currently supports Latin American and US Spanish,
    # but not the otherwise common es-ES tag.
    if result.casefold() == "es-es":
        result = "es-419"
    return [result]


def openrouter_audio_format(filename: str, content_type: str) -> str:
    """Resolve only formats verified for Scriber's OpenRouter MAI route."""

    suffix = os.path.splitext(str(filename or ""))[1].lower()
    if suffix in _OPENROUTER_AUDIO_FORMAT_BY_SUFFIX:
        return _OPENROUTER_AUDIO_FORMAT_BY_SUFFIX[suffix]
    normalized_content_type = str(content_type or "").split(";", 1)[0].strip().lower()
    if normalized_content_type in _OPENROUTER_AUDIO_FORMAT_BY_CONTENT_TYPE:
        return _OPENROUTER_AUDIO_FORMAT_BY_CONTENT_TYPE[normalized_content_type]
    raise ValueError("OpenRouter MAI requires verified WAV, MP3, or FLAC audio.")


def _build_openrouter_stt_json_body(
    audio_source: bytes | BinaryIO,
    *,
    model: str,
    audio_format: str,
    language: str,
    request_word_timestamps: bool = False,
) -> BinaryIO:
    """Build OpenRouter's base64 JSON body with bounded memory use."""

    request: dict[str, Any] = {
        "model": model,
        "input_audio": {
            "data": _OPENROUTER_JSON_AUDIO_SENTINEL,
            "format": audio_format,
        },
        "response_format": "json",
        "temperature": 0,
    }
    if language:
        request["language"] = language
    max_audio_bytes = OPENROUTER_STT_MAX_AUDIO_BYTES
    if model == _OPENROUTER_MAI25_MODEL:
        max_audio_bytes = min(max_audio_bytes, OPENROUTER_MAI25_MAX_AUDIO_BYTES)
        request["provider"] = {
            "options": {
                "azure": {
                    "enhancedMode": {
                        "enabled": True,
                        "modelOptions": {"transcribeStyle": "clean"},
                    }
                }
            }
        }
        if request_word_timestamps:
            request["response_format"] = "verbose_json"
            request["timestamp_granularities"] = ["word"]

    serialized = json.dumps(request, ensure_ascii=True, separators=(",", ":"))
    encoded_sentinel = json.dumps(_OPENROUTER_JSON_AUDIO_SENTINEL)
    prefix, marker, suffix = serialized.partition(encoded_sentinel)
    if not marker or encoded_sentinel in suffix:
        raise RuntimeError("OpenRouter STT request body could not be assembled safely.")

    body = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024, mode="w+b")  # noqa: SIM115
    try:
        audio_bytes = 0

        def write_audio(chunk: bytes | memoryview) -> None:
            nonlocal audio_bytes
            audio_bytes += len(chunk)
            if audio_bytes > max_audio_bytes:
                raise provider_transport_error(
                    "openrouter_stt", "audio_preparation", code="audio_limit_exceeded", retryable=False
                )
            body.write(base64.b64encode(chunk))

        body.write(prefix.encode("ascii"))
        body.write(b'"')
        if isinstance(audio_source, bytes):
            source_view = memoryview(audio_source)
            for offset in range(0, len(source_view), _OPENROUTER_BASE64_READ_BYTES):
                write_audio(source_view[offset : offset + _OPENROUTER_BASE64_READ_BYTES])
        else:
            pending = b""
            while chunk := audio_source.read(_OPENROUTER_BASE64_READ_BYTES):
                if not isinstance(chunk, bytes):
                    raise TypeError("OpenRouter STT audio source must yield bytes.")
                # Binary streams can return short reads. Only the last base64
                # block may contain padding, so carry up to two trailing bytes.
                chunk = pending + chunk
                boundary = len(chunk) - len(chunk) % 3
                write_audio(chunk[:boundary])
                pending = chunk[boundary:]
            if pending:
                write_audio(pending)
        body.write(b'"')
        body.write(suffix.encode("ascii"))
        if body.tell() > OPENROUTER_STT_MAX_REQUEST_BYTES:
            raise provider_transport_error(
                "openrouter_stt", "audio_preparation", code="audio_limit_exceeded", retryable=False
            )
        body.seek(0)
        return body
    except BaseException:
        body.close()
        raise


def _build_openrouter_stt_mp3_body(
    audio_source: bytes | BinaryIO,
    *,
    model: str,
    language: str,
    boundary: str,
    request_word_timestamps: bool = False,
) -> BinaryIO:
    """Spool a bounded multipart request without decoding/re-encoding MP3.

    Keep an independent body per attempt: aiohttp closes its upload stream,
    while the caller retains the original for an explicitly rejected 429.
    """
    if model == _OPENROUTER_MAI25_MODEL:
        raise ValueError("OpenRouter MAI-Transcribe-2.5 requires JSON for enhanced mode.")
    body = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024, mode="w+b")  # noqa: SIM115
    try:
        words = request_word_timestamps and model in OPENROUTER_MAI_STRUCTURED_MODELS
        fields = {"model": model, "response_format": "verbose_json" if words else "json", "temperature": "0"}
        if words:
            fields["timestamp_granularities[]"] = "word"
        if language:
            fields["language"] = language
        for name, value in fields.items():
            body.write(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        # Only a fixed synthetic filename reaches the provider.
        body.write(
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.mp3"\r\n'
            "Content-Type: audio/mpeg\r\n\r\n".encode("ascii")
        )
        audio_bytes = 0

        def write_audio(chunk: bytes | memoryview) -> None:
            nonlocal audio_bytes
            audio_bytes += len(chunk)
            if audio_bytes > OPENROUTER_STT_MAX_AUDIO_BYTES:
                raise provider_transport_error(
                    "openrouter_stt", "audio_preparation", code="audio_limit_exceeded", retryable=False
                )
            body.write(chunk)

        if isinstance(audio_source, bytes):
            source_view = memoryview(audio_source)
            for offset in range(0, len(source_view), _OPENROUTER_BASE64_READ_BYTES):
                write_audio(source_view[offset : offset + _OPENROUTER_BASE64_READ_BYTES])
        else:
            while chunk := audio_source.read(_OPENROUTER_BASE64_READ_BYTES):
                if not isinstance(chunk, bytes):
                    raise TypeError("OpenRouter STT audio source must yield bytes.")
                write_audio(chunk)
        body.write(f"\r\n--{boundary}--\r\n".encode("ascii"))
        if body.tell() - audio_bytes > 4096:
            raise ValueError("OpenRouter STT multipart fields exceed the bounded request framing.")
        body.seek(0)
        return body
    except BaseException:
        body.close()
        raise


def _report_progress(on_progress: Callable[[str], None] | None, message: str) -> None:
    if not on_progress:
        return
    try:
        on_progress(message)
    except Exception as exc:
        logger.debug("Cloud STT progress callback failed: {}", type(exc).__name__)


def _terms_from_vocab(custom_vocab: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for raw in str(custom_vocab or "").replace("\n", ",").replace(";", ",").split(","):
        term = " ".join(raw.strip().split())
        if not term:
            continue
        key = term.casefold()
        if key in seen:
            continue
        seen.add(key)
        terms.append(term)
    return terms


def _deepgram_custom_vocab_param(model: str) -> str:
    normalized = str(model or "").strip().lower()
    return "keyterm" if normalized.startswith("nova-3") else "keywords"


def _format_speaker_segments(segments: list[dict[str, Any]]) -> str:
    speaker_map: dict[str, int] = {}
    next_speaker = 1
    blocks: list[tuple[int, list[str]]] = []

    for segment in segments:
        text = str(
            segment.get("text")
            or segment.get("transcript")
            or segment.get("word")
            or segment.get("punctuated_word")
            or ""
        ).strip()
        if not text:
            continue
        speaker_raw = None
        for speaker_key in ("speaker", "speaker_id", "speaker_label", "attendee"):
            value = segment.get(speaker_key)
            if value not in (None, ""):
                speaker_raw = value
                break
        if speaker_raw in (None, ""):
            if not blocks or blocks[-1][0] != 0:
                blocks.append((0, [text]))
            else:
                blocks[-1][1].append(text)
            continue

        speaker_key = str(speaker_raw).strip()
        speaker_num = speaker_map.get(speaker_key)
        if speaker_num is None:
            speaker_num = next_speaker
            speaker_map[speaker_key] = speaker_num
            next_speaker += 1
        if not blocks or blocks[-1][0] != speaker_num:
            blocks.append((speaker_num, [text]))
        else:
            blocks[-1][1].append(text)

    lines: list[str] = []
    for speaker_num, parts in blocks:
        text = " ".join(part.strip() for part in parts if part.strip()).strip()
        if not text:
            continue
        lines.append(text if speaker_num == 0 else f"[Speaker {speaker_num}]: {text}")
    return "\n\n".join(lines).strip()


def deepgram_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    results = payload.get("results") if isinstance(payload.get("results"), dict) else {}
    channels = results.get("channels") if isinstance(results.get("channels"), list) else []
    if not channels:
        return ""
    alternatives = channels[0].get("alternatives") if isinstance(channels[0], dict) else []
    if not alternatives:
        return ""
    alternative = alternatives[0] if isinstance(alternatives[0], dict) else {}
    words = alternative.get("words") if isinstance(alternative.get("words"), list) else []
    if prefer_speaker_labels and words and any("speaker" in word for word in words if isinstance(word, dict)):
        formatted = _format_speaker_segments([word for word in words if isinstance(word, dict)])
        if formatted:
            return formatted
    return str(alternative.get("transcript") or "").strip()


async def transcribe_with_deepgram_pre_recorded(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    model: str | None = None,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = True,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
) -> dict[str, Any]:
    _report_progress(on_progress, "Uploading audio...")
    _report_progress(on_progress, "Processing transcription...")

    model = str(model or Config.DEEPGRAM_MODEL or "nova-3").strip() or "nova-3"
    params: list[tuple[str, str]] = [
        ("model", model),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("diarize", "true" if diarize else "false"),
    ]
    language_code = provider_language_code(language)
    if language_code:
        params.append(("language", language_code))
    vocab_param = _deepgram_custom_vocab_param(model)
    for term in _terms_from_vocab(custom_vocab)[:100]:
        params.append((vocab_param, term))

    headers = {
        "Authorization": f"Token {api_key}",
        "Content-Type": content_type,
    }
    async with session.post(
        "https://api.deepgram.com/v1/listen",
        params=params,
        data=audio_source,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=timeout_secs),
    ) as response:
        raw = await read_response_text_limited(response, 64 * 1024 * 1024)
        if response.status >= 400:
            raise provider_transport_error(
                "deepgram",
                "transcription",
                status=response.status,
                response_body=raw,
            )
        if not raw:
            return {}
        parsed = parse_provider_json_response(
            "deepgram",
            "transcription_response",
            raw,
        )
        return parsed if isinstance(parsed, dict) else {}


def openai_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    for key in ("segments", "words"):
        segments = payload.get(key)
        segment_list = (
            [segment for segment in segments if isinstance(segment, dict)] if isinstance(segments, list) else []
        )
        if prefer_speaker_labels and segment_list:
            formatted = _format_speaker_segments(segment_list)
            if formatted:
                return formatted
    return str(payload.get("text") or "").strip()


def gemini_transcript_payload_to_text(payload: dict[str, Any]) -> str:
    output_text = payload.get("output_text") or payload.get("outputText")
    if isinstance(output_text, str):
        return output_text.strip()

    step_text: list[str] = []
    steps = payload.get("steps") if isinstance(payload.get("steps"), list) else []
    for step in steps:
        if not isinstance(step, dict):
            continue
        content = step.get("content") if isinstance(step.get("content"), list) else []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                step_text.append(item["text"])
    if step_text:
        return "".join(step_text).strip()

    # Compatibility with transcripts created before the dedicated Transcribe
    # model, which used generateContent.
    candidates = payload.get("candidates") if isinstance(payload.get("candidates"), list) else []
    if not candidates:
        return ""
    first = candidates[0] if isinstance(candidates[0], dict) else {}
    content = first.get("content") if isinstance(first.get("content"), dict) else {}
    parts = content.get("parts") if isinstance(content.get("parts"), list) else []
    return "".join(
        str(part.get("text") or "") for part in parts if isinstance(part, dict) and isinstance(part.get("text"), str)
    ).strip()


def _require_completed_gemini_interaction(payload: dict[str, Any]) -> dict[str, Any]:
    """Reject successful HTTP responses that are not completed interactions."""
    status = str(payload.get("status") or "").strip().lower()
    if status == "completed":
        return payload
    status_codes = {
        "budget_exceeded",
        "cancelled",
        "failed",
        "in_progress",
        "incomplete",
        "queued",
    }
    code = f"interaction_{status}" if status in status_codes else "interaction_invalid_status"
    raise provider_transport_error(
        "gemini",
        "transcription",
        code=code,
    )


async def _delete_gemini_file(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    file_name: str,
) -> None:
    if not file_name:
        return
    try:
        async with session.delete(
            f"https://generativelanguage.googleapis.com/v1beta/{file_name}",
            params={"key": api_key},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status >= 400:
                logger.debug("Gemini file cleanup returned status {}", response.status)
    except Exception as exc:
        logger.debug(
            "Gemini file cleanup failed (error_type={})",
            type(exc).__name__,
        )


async def _upload_gemini_file(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    audio_size: int,
    filename: str,
    content_type: str,
) -> dict[str, Any]:
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(audio_size),
        "X-Goog-Upload-Header-Content-Type": content_type,
    }
    start_payload = {"file": {"displayName": filename or "scriber-audio"}}
    async with session.post(
        "https://generativelanguage.googleapis.com/upload/v1beta/files",
        params={"key": api_key},
        json=start_payload,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=60),
    ) as response:
        raw = await read_response_text_limited(response, 64 * 1024 * 1024)
        if response.status >= 400:
            raise provider_transport_error(
                "gemini",
                "file_upload_start",
                status=response.status,
                response_body=raw,
            )
        upload_url = response.headers.get("X-Goog-Upload-URL", "")
        if not upload_url:
            raise RuntimeError("Gemini file upload did not return an upload URL.")

    async with session.post(
        upload_url,
        data=audio_source,
        headers={
            "Content-Length": str(audio_size),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        timeout=aiohttp.ClientTimeout(total=900),
    ) as response:
        raw = await read_response_text_limited(response, 64 * 1024 * 1024)
        if response.status >= 400:
            raise provider_transport_error(
                "gemini",
                "file_upload",
                status=response.status,
                response_body=raw,
            )
        payload = parse_provider_json_response(
            "gemini",
            "file_upload_response",
            raw,
            empty_value={},
        )

    file_info = payload.get("file") if isinstance(payload.get("file"), dict) else {}
    if not file_info.get("uri"):
        raise provider_transport_error(
            "gemini",
            "file_upload_response",
            code="missing_file_uri",
        )
    return file_info


def _gemini_file_state(file_info: dict[str, Any]) -> str:
    state = file_info.get("state")
    if isinstance(state, dict):
        state = state.get("name") or state.get("value")
    return str(state or "").strip().upper()


async def _wait_for_gemini_file_active(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    file_info: dict[str, Any],
    timeout_secs: float,
) -> dict[str, Any]:
    file_name = str(file_info.get("name") or "").strip()
    if not file_name:
        raise RuntimeError("Gemini file upload response did not include a file name.")
    timeout = env_float(
        "SCRIBER_GEMINI_FILE_PROCESSING_TIMEOUT_SEC",
        min(300.0, max(1.0, float(timeout_secs))),
        minimum=1.0,
        maximum=max(1.0, float(timeout_secs)),
    )
    poll_interval = env_float(
        "SCRIBER_GEMINI_FILE_PROCESSING_POLL_SEC",
        1.0,
        minimum=0.25,
        maximum=10.0,
    )
    started_at = asyncio.get_running_loop().time()
    current = file_info
    while True:
        state = _gemini_file_state(current)
        if state == "ACTIVE":
            return current
        if state == "FAILED":
            raise provider_transport_error(
                "gemini",
                "file_processing",
                code="failed",
            )
        if asyncio.get_running_loop().time() - started_at >= timeout:
            raise TimeoutError(f"Gemini file processing timed out after {timeout:.1f}s")
        await asyncio.sleep(poll_interval)
        async with session.get(
            f"https://generativelanguage.googleapis.com/v1beta/{file_name}",
            params={"key": api_key},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as response:
            raw = await read_response_text_limited(response, 1024 * 1024)
            if response.status >= 400:
                raise provider_transport_error(
                    "gemini",
                    "file_status",
                    status=response.status,
                    response_body=raw,
                )
            parsed = parse_provider_json_response(
                "gemini",
                "file_status_response",
                raw,
                empty_value={},
            )
            if not isinstance(parsed, dict):
                raise RuntimeError("Gemini file status response was invalid.")
            current = parsed.get("file") if isinstance(parsed.get("file"), dict) else parsed


def _gemini_audio_source_size(audio_source: bytes | BinaryIO) -> int:
    if isinstance(audio_source, bytes):
        return len(audio_source)
    try:
        audio_source.seek(0, os.SEEK_END)
        size = int(audio_source.tell())
        audio_source.seek(0)
        return max(0, size)
    except AttributeError, OSError:
        return -1


def _spool_gemini_audio_source(audio_source: BinaryIO) -> tuple[BinaryIO, int]:
    # Ownership is transferred to the caller on success and closed locally on failure.
    spooled_source = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024)  # noqa: SIM115
    try:
        while chunk := audio_source.read(1024 * 1024):
            spooled_source.write(chunk)
        audio_size = int(spooled_source.tell())
        spooled_source.seek(0)
        return spooled_source, audio_size
    except BaseException:
        spooled_source.close()
        raise


async def transcribe_with_gemini_audio(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    model: str | None = None,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
) -> dict[str, Any]:
    model = (
        str(model or Config.GEMINI_STT_MODEL or Config.DEFAULT_GEMINI_STT_MODEL).strip()
        or Config.DEFAULT_GEMINI_STT_MODEL
    )
    if model != Config.DEFAULT_GEMINI_STT_MODEL:
        # The former generateContent route accepted general Gemini models. The
        # Interactions transcription contract is exact: reject legacy/custom
        # pins before uploading audio instead of failing after billable work.
        raise provider_transport_error(
            "gemini",
            "transcription",
            code="model_not_available",
            retryable=False,
        )

    audio_size = _gemini_audio_source_size(audio_source)
    if audio_size == 0:
        return {}

    mime_type = content_type or "audio/wav"
    terms = _terms_from_vocab(custom_vocab)[:100]
    mode: dict[str, Any] = {"type": "smart"}
    if diarize:
        mode = {
            "type": "verbatim",
            "diarization_mode": "speaker",
            "timestamp_granularities": ["word"],
        }
    transcription_config: dict[str, Any] = {
        "language_codes": gemini_language_codes(language),
        "mode": mode,
    }
    if terms:
        transcription_config["custom_vocabulary"] = terms
    url = "https://generativelanguage.googleapis.com/v1beta/interactions"

    file_name = ""
    spooled_source: BinaryIO | None = None
    try:
        _report_progress(on_progress, "Uploading audio...")
        if audio_size < 0:
            # Files API uploads require a trustworthy content length.
            spooled_source, audio_size = await asyncio.to_thread(
                _spool_gemini_audio_source,
                audio_source,
            )
            audio_source = spooled_source
            if not audio_size:
                return {}
        file_info = await _upload_gemini_file(
            session=session,
            api_key=api_key,
            audio_source=audio_source,
            audio_size=audio_size,
            filename=filename,
            content_type=mime_type,
        )
        file_name = str(file_info.get("name") or "")
        _report_progress(on_progress, "Processing uploaded audio...")
        file_info = await _wait_for_gemini_file_active(
            session=session,
            api_key=api_key,
            file_info=file_info,
            timeout_secs=timeout_secs,
        )
        file_uri = str(file_info.get("uri") or "").strip()
        if not file_uri:
            raise RuntimeError("Gemini file upload response did not include a file URI.")

        _report_progress(on_progress, "Processing transcription...")
        payload = {
            "model": model,
            "input": [
                {
                    "type": "audio",
                    "uri": file_uri,
                    "mime_type": str(file_info.get("mimeType") or file_info.get("mime_type") or mime_type),
                }
            ],
            "generation_config": {"transcription_config": transcription_config},
            "store": False,
        }
        async with session.post(
            url,
            headers={"x-goog-api-key": api_key},
            json=payload,
            timeout=aiohttp.ClientTimeout(total=timeout_secs),
        ) as response:
            raw = await read_response_text_limited(response, 64 * 1024 * 1024)
            if response.status >= 400:
                raise provider_transport_error(
                    "gemini",
                    "transcription",
                    status=response.status,
                    response_body=raw,
                )
            parsed = parse_provider_json_response(
                "gemini",
                "transcription_response",
                raw,
                empty_value={},
            )
            if not isinstance(parsed, dict):
                raise provider_transport_error(
                    "gemini",
                    "transcription",
                    code="interaction_invalid_response",
                )
            return _require_completed_gemini_interaction(parsed)
    finally:
        if file_name:
            await _delete_gemini_file(session=session, api_key=api_key, file_name=file_name)
        if spooled_source is not None:
            await asyncio.to_thread(spooled_source.close)


async def transcribe_with_openai_audio_transcription(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    model: str,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
) -> dict[str, Any]:
    _report_progress(on_progress, "Uploading audio...")
    _report_progress(on_progress, "Processing transcription...")

    form = aiohttp.FormData()
    form.add_field("file", audio_source, filename=filename, content_type=content_type)
    form.add_field("model", model)
    response_format = "diarized_json" if diarize and "diarize" in model.lower() else "verbose_json"
    form.add_field("response_format", response_format)
    # The local speaker fallback needs real word intervals. OpenAI only returns
    # timestamp granularities with verbose_json; the diarize model explicitly
    # does not accept this option and already returns native speaker segments.
    if response_format == "verbose_json":
        form.add_field("timestamp_granularities[]", "word")
    language_code = provider_language_code(language)
    if language_code:
        form.add_field("language", language_code)
    prompt = ", ".join(_terms_from_vocab(custom_vocab)[:200])
    if prompt:
        form.add_field("prompt", prompt)

    async with session.post(
        "https://api.openai.com/v1/audio/transcriptions",
        data=form,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=aiohttp.ClientTimeout(total=timeout_secs),
    ) as response:
        raw = await read_response_text_limited(response, 64 * 1024 * 1024)
        if response.status >= 400:
            raise provider_transport_error(
                "openai",
                "transcription",
                status=response.status,
                response_body=raw,
            )
        if not raw:
            return {}
        parsed = parse_provider_json_response(
            "openai",
            "transcription_response",
            raw,
        )
        return parsed if isinstance(parsed, dict) else {"text": raw}


def _openrouter_retry_delay(header: str | None, attempt: int) -> float:
    """Honor seconds or an HTTP date; malformed hints use bounded backoff."""
    value = str(header or "").strip()
    if value.isascii() and value.isdecimal():
        return float(value) if len(value) <= 10 else float("inf")
    if value:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is not None:
                return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
        except TypeError, ValueError, OverflowError:
            pass
    return 0.5 * (2**attempt) + random.uniform(0.0, 0.25)


async def transcribe_with_openrouter_audio_transcription(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    model: str = OPENROUTER_MAI_TRANSCRIBE_MODEL,
    language: Language | str | None,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    request_word_timestamps: bool = False,
    before_request: Callable[[], Awaitable[None]] | None = None,
    on_rejection: Callable[[int], None] | None = None,
    on_success: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Transcribe verified audio through OpenRouter's dedicated STT endpoint."""

    selected_model = str(model or "").strip() or OPENROUTER_MAI_TRANSCRIBE_MODEL
    if selected_model not in OPENROUTER_MAI_TRANSCRIBE_MODELS:
        raise ValueError("OpenRouter STT has no verified exact model contract.")
    audio_format = openrouter_audio_format(filename, content_type)
    language_code = provider_language_code(language)

    source_position = None
    if not isinstance(audio_source, bytes):
        try:
            if audio_source.seekable():
                source_position = audio_source.tell()
        except AttributeError, OSError:
            pass
    replayable = isinstance(audio_source, bytes) or source_position is not None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_secs
    retry_deadline = None
    error: ProviderTransportError | None = None

    # One deadline covers all attempts, including preparation and backoff. The
    # caller's Live Mic stop deadline may cancel this operation earlier.
    async with asyncio.timeout_at(deadline):
        for attempt in range(_OPENROUTER_STT_MAX_ATTEMPTS):
            if attempt and source_position is not None:
                await to_thread_cancellation_barrier(audio_source.seek, source_position)
            _report_progress(on_progress, "Preparing audio...")
            # aiohttp owns/closes each uploaded body. Rebuild from the retained
            # audio, never reuse the first request's possibly closed file handle.
            request_content_type = "application/json"
            # Only JSON carries the provider-specific enhanced-mode options for MAI 2.5.
            if audio_format == "mp3" and selected_model != _OPENROUTER_MAI25_MODEL:
                boundary = uuid4().hex
                request_content_type = f"multipart/form-data; boundary={boundary}"
                preparation = asyncio.to_thread(
                    _build_openrouter_stt_mp3_body,
                    audio_source,
                    model=selected_model,
                    language=language_code,
                    boundary=boundary,
                    request_word_timestamps=request_word_timestamps,
                )
            else:
                preparation = asyncio.to_thread(
                    _build_openrouter_stt_json_body,
                    audio_source,
                    model=selected_model,
                    audio_format=audio_format,
                    language=language_code,
                    request_word_timestamps=request_word_timestamps,
                )
            body, pending_cancel = await await_with_delayed_cancellation(preparation)
            try:
                if pending_cancel is not None:
                    raise pending_cancel
                if error is not None and retry_deadline is not None and loop.time() >= retry_deadline:
                    raise error
                body.seek(0, os.SEEK_END)
                request_bytes = body.tell()
                body.seek(0)
                _report_progress(on_progress, "Uploading audio...")
                _report_progress(on_progress, "Processing transcription...")
                if before_request is not None:
                    # Local multipart spooling is still safely resumable. Place
                    # the durable acceptance fence immediately before HTTP.
                    await before_request()
                async with session.post(
                    OPENROUTER_STT_URL,
                    data=body,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": request_content_type,
                        "HTTP-Referer": "https://scriber.local",
                        "X-OpenRouter-Title": "Scriber",
                    },
                    timeout=aiohttp.ClientTimeout(total=max(0.001, deadline - loop.time())),
                ) as response:
                    raw = await read_response_text_limited(response, 64 * 1024 * 1024)
                    if response.status < 400:
                        parsed = (
                            parse_provider_json_response("openrouter_stt", "transcription_response", raw) if raw else {}
                        )
                        payload = parsed if isinstance(parsed, dict) else {"text": raw}
                        if on_success is not None:
                            # Own the paid result before either the response's
                            # async exit or the request-body cleanup can cancel.
                            await on_success(payload)
                        return payload
                    error = provider_transport_error(
                        "openrouter_stt",
                        "transcription",
                        status=response.status,
                        response_body=raw,
                        request_bytes=request_bytes,
                    )
                    if on_rejection is not None:
                        on_rejection(response.status)
                    if (
                        response.status != 429
                        or error.reason == "insufficient_credits"
                        or not replayable
                        or attempt + 1 == _OPENROUTER_STT_MAX_ATTEMPTS
                    ):
                        raise error
                    delay = _openrouter_retry_delay(getattr(response, "headers", {}).get("Retry-After"), attempt)
            finally:
                await to_thread_cancellation_barrier(body.close)

            # Release the response/connection and request file before waiting.
            # Never shorten a server hint to fit the interactive retry budget.
            if retry_deadline is None:
                retry_deadline = min(deadline, loop.time() + _OPENROUTER_STT_RETRY_WINDOW_SECONDS)
            if loop.time() + delay >= retry_deadline:
                raise error
            logger.warning(
                "OpenRouter STT HTTP 429: retry {}/{} after {:.2f}s", attempt + 2, _OPENROUTER_STT_MAX_ATTEMPTS, delay
            )
            _report_progress(on_progress, "Waiting before retrying transcription...")
            await asyncio.sleep(delay)

    raise AssertionError("OpenRouter STT attempt limit must produce a result or error")


async def transcribe_openrouter_file(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    path: Path,
    content_type: str,
    language: Language | str | None,
    model: str = OPENROUTER_MAI_TRANSCRIBE_MODEL,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    request_word_timestamps: bool | None = None,
    checkpoint: Any = None,
) -> dict[str, Any]:
    """Keep in-budget MP3 intact; checkpoint and reconcile necessary overlaps."""
    from src import openrouter_audio
    from src.core.provider_audio_formats import OPENROUTER_MAI2_MAX_AUDIO_DURATION_MS
    from src.file_transcription_parts import transcribe_mp3_parts, validate_part_result

    structured = model in OPENROUTER_MAI_STRUCTURED_MODELS
    words = request_word_timestamps is not False and structured
    max_audio_bytes = openrouter_audio.OPENROUTER_STT_MAX_AUDIO_BYTES
    if model == _OPENROUTER_MAI25_MODEL:
        max_audio_bytes = min(max_audio_bytes, OPENROUTER_MAI25_MAX_AUDIO_BYTES)

    if openrouter_audio_format(path.name, content_type) != "mp3":
        # Preserve exact WAV/FLAC requests already frozen in legacy jobs.
        with path.open("rb") as source:
            return await transcribe_with_openrouter_audio_transcription(
                session=session,
                api_key=api_key,
                audio_source=source,
                filename=path.name,
                content_type=content_type,
                model=model,
                language=language,
                on_progress=on_progress,
                timeout_secs=timeout_secs,
                request_word_timestamps=words and model == _OPENROUTER_MAI25_MODEL,
            )

    async def transcribe(part: openrouter_audio.OpenRouterAudioPart) -> dict[str, Any]:
        def progress(message: str) -> None:
            _report_progress(
                on_progress,
                f"Transcribing part {part.index} of {part.count}..." if part.count > 1 else message,
            )

        progress("Preparing audio...")
        request_fenced = False
        last_rejection: int | None = None

        async def before_request() -> None:
            nonlocal request_fenced, last_rejection
            if not request_fenced:
                await checkpoint.mark_started(part.index)
                request_fenced = True
            last_rejection = None

        def on_rejection(status: int) -> None:
            nonlocal last_rejection
            last_rejection = status

        async def on_success(payload: dict[str, Any]) -> None:
            validate_part_result("openrouter_stt", payload)
            await checkpoint.save_success(part.index, payload)

        with part.path.open("rb") as source:
            try:
                return await transcribe_with_openrouter_audio_transcription(
                    session=session,
                    api_key=api_key,
                    audio_source=source,
                    filename="audio.mp3",
                    content_type="audio/mpeg",
                    model=model,
                    language=language,
                    on_progress=progress,
                    timeout_secs=timeout_secs,
                    request_word_timestamps=words,
                    before_request=before_request if checkpoint else None,
                    on_rejection=on_rejection if checkpoint else None,
                    on_success=on_success if checkpoint else None,
                )
            except BaseException as exc:
                if checkpoint and last_rejection == 429 and not isinstance(exc, ProviderTransportError):
                    # Cancellation during known-rejected 429 backoff or local
                    # body rebuilding must not turn an unsent retry ambiguous.
                    await checkpoint.mark_rejected(part.index, last_rejection)
                raise

    return await transcribe_mp3_parts(
        source=path,
        provider="openrouter_stt",
        max_audio_bytes=max_audio_bytes,
        max_duration_ms=OPENROUTER_MAI2_MAX_AUDIO_DURATION_MS if structured else None,
        target_audio_bytes=openrouter_audio.OPENROUTER_PART_TARGET_BYTES,
        request_shape={
            "provider": "openrouter_stt",
            "model": model,
            "language": provider_language_code(language),
            "response_format": "verbose_json" if words else "json",
            "timestamp_granularity": "word" if words else None,
            **({"enhanced_mode": True, "transcribe_style": "clean"} if model == _OPENROUTER_MAI25_MODEL else {}),
        },
        transcribe=transcribe,
        checkpoint=checkpoint,
        request_start_managed=True,
        timeout_secs=timeout_secs,
    )


def speechmatics_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    results = payload.get("results") if isinstance(payload.get("results"), list) else []
    if prefer_speaker_labels and results:
        segments: list[dict[str, Any]] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            alternatives = item.get("alternatives") if isinstance(item.get("alternatives"), list) else []
            if not alternatives:
                continue
            alternative = alternatives[0] if isinstance(alternatives[0], dict) else {}
            content = str(alternative.get("content") or "").strip()
            if not content:
                continue
            speaker_value = alternative.get("speaker")
            if speaker_value in (None, ""):
                speaker_value = item.get("speaker")
            segments.append(
                {
                    "text": content,
                    "speaker": speaker_value,
                }
            )
        formatted = _format_speaker_segments(segments)
        if formatted:
            return formatted

    if isinstance(payload.get("transcript"), str):
        return str(payload.get("transcript") or "").strip()

    words: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        result_type = str(item.get("type") or "").lower()
        if result_type not in {"word", "punctuation"}:
            continue
        alternatives = item.get("alternatives") if isinstance(item.get("alternatives"), list) else []
        if not alternatives:
            continue
        content = str(alternatives[0].get("content") or "").strip()
        if not content:
            continue
        if result_type == "punctuation" and words:
            words[-1] += content
        else:
            words.append(content)
    return " ".join(words).strip()


async def _delete_speechmatics_job(
    *,
    session: aiohttp.ClientSession,
    base_url: str,
    api_key: str,
    job_id: str,
) -> None:
    if not job_id:
        return
    try:
        async with session.delete(
            f"{base_url}/jobs/{job_id}",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status >= 400 and response.status != 404:
                logger.debug(
                    "Speechmatics job cleanup returned status {}",
                    response.status,
                )
    except Exception as exc:
        logger.debug(
            "Speechmatics job cleanup failed (error_type={})",
            type(exc).__name__,
        )


async def transcribe_with_speechmatics_batch(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = True,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    poll_interval_secs: float = 1.0,
    base_url: str | None = None,
    raw_transport: Callable[..., Any] | None = None,
    on_response_complete: Callable[[], None] | None = None,
    audio_preparation_implementation: str | None = None,
) -> dict[str, Any]:
    base_url = str(
        base_url
        or os.getenv(
            "SCRIBER_SPEECHMATICS_BATCH_BASE_URL",
            SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
        )
    ).rstrip("/")
    language_code = provider_language_code(language) or os.getenv("SCRIBER_SPEECHMATICS_DEFAULT_LANGUAGE", "en")
    transcription_config: dict[str, Any] = {
        "language": language_code,
        "operating_point": "enhanced",
    }
    terms = _terms_from_vocab(custom_vocab)[:1000]
    if terms:
        transcription_config["additional_vocab"] = [{"content": term} for term in terms]
    if diarize:
        transcription_config["diarization"] = "speaker"
    config = {"type": "transcription", "transcription_config": transcription_config}

    if raw_transport is not None:
        _report_progress(on_progress, "Uploading audio...")
        _report_progress(on_progress, "Processing transcription...")
        payload = await raw_transport(
            session=session,
            base_url=base_url,
            api_key=api_key,
            audio_source=audio_source,
            filename=filename,
            content_type=content_type,
            config=config,
            timeout_secs=timeout_secs,
            poll_interval_secs=poll_interval_secs,
            audio_preparation_implementation=(audio_preparation_implementation),
        )
        if not isinstance(payload, dict):
            raise RuntimeError("Speechmatics batch transport returned invalid JSON-v2")
        _report_progress(on_progress, "Retrieving transcript...")
        if on_response_complete is not None:
            on_response_complete()
        return payload

    form = aiohttp.FormData()
    form.add_field("config", json.dumps(config), content_type="application/json")
    form.add_field("data_file", audio_source, filename=filename, content_type=content_type)

    _report_progress(on_progress, "Uploading audio...")
    async with session.post(
        f"{base_url}/jobs/",
        data=form,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=aiohttp.ClientTimeout(total=min(timeout_secs, 300.0)),
    ) as response:
        raw = await read_response_text_limited(response, 64 * 1024 * 1024)
        if response.status >= 400:
            raise provider_transport_error(
                "speechmatics",
                "batch_job_start",
                status=response.status,
                response_body=raw,
            )
        start_payload = parse_provider_json_response(
            "speechmatics",
            "batch_job_response",
            raw,
            empty_value={},
        )

    job_id = str(start_payload.get("id") or (start_payload.get("job") or {}).get("id") or "").strip()
    if not job_id:
        raise provider_transport_error(
            "speechmatics",
            "batch_job_response",
            code="missing_job_id",
        )

    try:
        _report_progress(on_progress, "Processing transcription...")
        started_at = asyncio.get_running_loop().time()
        while True:
            if asyncio.get_running_loop().time() - started_at > timeout_secs:
                raise TimeoutError("Speechmatics batch transcription timed out")
            async with session.get(
                f"{base_url}/jobs/{job_id}",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                raw = await read_response_text_limited(response, 64 * 1024 * 1024)
                if response.status >= 400:
                    raise provider_transport_error(
                        "speechmatics",
                        "batch_status",
                        status=response.status,
                        response_body=raw,
                    )
                status_payload = parse_provider_json_response(
                    "speechmatics",
                    "batch_status_response",
                    raw,
                    empty_value={},
                )
            job_payload = status_payload.get("job") if isinstance(status_payload.get("job"), dict) else status_payload
            status = str(job_payload.get("status") or "").strip().lower()
            if status in {"done", "completed", "success", "succeeded"}:
                break
            if status in {"rejected", "failed", "error"}:
                raise provider_transport_error(
                    "speechmatics",
                    "batch_transcription",
                    code=status,
                )
            await asyncio.sleep(max(0.25, poll_interval_secs))

        _report_progress(on_progress, "Retrieving transcript...")
        async with session.get(
            f"{base_url}/jobs/{job_id}/transcript",
            params={"format": "json-v2"},
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=aiohttp.ClientTimeout(total=60),
        ) as response:
            raw = await read_response_text_limited(response, 64 * 1024 * 1024)
            if response.status >= 400:
                raise provider_transport_error(
                    "speechmatics",
                    "batch_transcript",
                    status=response.status,
                    response_body=raw,
                )
            parsed = parse_provider_json_response(
                "speechmatics",
                "batch_transcript_response",
                raw,
                empty_value={},
            )
            payload = parsed if isinstance(parsed, dict) else {}
            if on_response_complete is not None:
                on_response_complete()
            return payload
    finally:
        await _delete_speechmatics_job(
            session=session,
            base_url=base_url,
            api_key=api_key,
            job_id=job_id,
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
                return await transcribe_with_deepgram_pre_recorded(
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
                return await transcribe_with_openai_audio_transcription(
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
                return await transcribe_with_gemini_audio(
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
                return await transcribe_with_gladia_pre_recorded(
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
            return await transcribe_with_speechmatics_batch(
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
