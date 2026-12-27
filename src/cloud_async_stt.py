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
import re
import tempfile
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

import aiohttp
from loguru import logger
from pipecat.transcriptions.language import Language

from src.audio_prepare import PreparedProviderAudio
from src.config import Config
from src.core.media_progress import PartProgressCallback
from src.core.provider_audio_formats import (
    OPENROUTER_MAI25_MAX_AUDIO_BYTES,
    OPENROUTER_MAI_STRUCTURED_MODELS,
    OPENROUTER_STT_MAX_AUDIO_BYTES,
    OPENROUTER_STT_MAX_REQUEST_BYTES,
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
)
from src.core.provider_errors import (
    ProviderTransportError,
    parse_provider_json_response,
    provider_transport_error,
)
from src.core.provider_text import first_record, records, speaker_blocks, vocabulary_terms
from src.core.speechmatics_language import SPEECHMATICS_LANGUAGE_PACKS, speechmatics_language
from src.gladia_stt import (
    provider_language_code,
    transcribe_with_gladia_pre_recorded as transcribe_with_gladia_pre_recorded,
)
from src.runtime.audio_spool import (
    pcm_stream_to_wav as _pcm_stream_to_wav,  # noqa: F401
)
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.env_values import env_float
from src.runtime.http_response import read_response_text_limited
from src.runtime.provider_progress import job_poll_delay, report_progress
from src.runtime.remote_cleanup import remote_copy
from src.runtime.task_supervisor import AsyncTaskSupervisor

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
    audio_source: bytes | IO[bytes],
    *,
    model: str,
    audio_format: str,
    language: str,
    request_word_timestamps: bool = False,
) -> IO[bytes]:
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
    audio_source: bytes | IO[bytes],
    *,
    model: str,
    language: str,
    boundary: str,
    request_word_timestamps: bool = False,
) -> IO[bytes]:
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


def _deepgram_custom_vocab_param(model: str) -> str:
    normalized = str(model or "").strip().lower()
    return "keyterm" if normalized.startswith("nova-3") else "keywords"


def _speaker_segments(segments: Iterable[dict[str, Any]]) -> Iterator[tuple[str | None, str]]:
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
        for key in ("speaker", "speaker_id", "speaker_label", "attendee"):
            speaker = segment.get(key)
            if speaker not in (None, ""):
                yield str(speaker).strip(), text
                break
        else:
            yield None, text


def deepgram_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    results = payload.get("results")
    if not isinstance(results, dict):
        return ""
    channel = first_record(results.get("channels"))
    alternative = first_record(channel.get("alternatives"))
    if prefer_speaker_labels:
        words = alternative.get("words")
        if any("speaker" in word for word in records(words)):
            formatted = speaker_blocks(_speaker_segments(records(words)))
            if formatted:
                return formatted
    return str(alternative.get("transcript") or "").strip()


async def transcribe_with_deepgram_pre_recorded(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | IO[bytes],
    filename: str,
    content_type: str,
    model: str | None = None,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = True,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
) -> dict[str, Any]:
    report_progress(on_progress, "Uploading audio...")
    report_progress(on_progress, "Processing transcription...")

    model = str(model or Config.DEEPGRAM_MODEL or "nova-3").strip() or "nova-3"
    params: list[tuple[str, str]] = [
        ("model", model),
        ("smart_format", "true"),
        ("punctuate", "true"),
        ("diarize", "true" if diarize else "false"),
    ]
    language_code = provider_language_code(language)
    # Without either parameter Deepgram transcribes every language as English.
    params.append(("language", language_code) if language_code else ("detect_language", "true"))
    vocab_param = _deepgram_custom_vocab_param(model)
    for term in vocabulary_terms(custom_vocab, limit=100):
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
    if prefer_speaker_labels:
        for key in ("segments", "words"):
            formatted = speaker_blocks(_speaker_segments(records(payload.get(key))))
            if formatted:
                return formatted
    return str(payload.get("text") or "").strip()


def gemini_transcript_payload_to_text(payload: dict[str, Any]) -> str:
    output_text = payload.get("output_text") or payload.get("outputText")
    if isinstance(output_text, str):
        return output_text.strip()

    step_text = [
        item["text"]
        for step in records(payload.get("steps"))
        for item in records(step.get("content"))
        if isinstance(item.get("text"), str)
    ]
    if step_text:
        return "".join(step_text).strip()

    # Older generateContent transcripts contain parts on the first candidate.
    content = first_record(payload.get("candidates")).get("content")
    if not isinstance(content, dict):
        return ""
    return "".join(item["text"] for item in records(content.get("parts")) if isinstance(item.get("text"), str)).strip()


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
    # Even a malformed upload response can contain the file ID. Never turn
    # another resource path from that response into a credentialed DELETE.
    if not re.fullmatch(r"files/[A-Za-z0-9_-]+", file_name):
        return
    try:
        async with session.delete(
            f"https://generativelanguage.googleapis.com/v1beta/{file_name}",
            params={"key": api_key},
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status >= 300 and response.status != 404:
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
    audio_source: bytes | IO[bytes],
    audio_size: int,
    filename: str,
    content_type: str,
    on_uploaded: Callable[[object], str],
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
        on_uploaded(file_info.get("name"))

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
        updated_file = parsed.get("file")
        current = updated_file if isinstance(updated_file, dict) else parsed


def _gemini_audio_source_size(audio_source: bytes | IO[bytes]) -> int:
    if isinstance(audio_source, bytes):
        return len(audio_source)
    try:
        audio_source.seek(0, os.SEEK_END)
        size = int(audio_source.tell())
        audio_source.seek(0)
        return max(0, size)
    except AttributeError, OSError:
        return -1


def _spool_gemini_audio_source(audio_source: IO[bytes]) -> tuple[IO[bytes], int]:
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
    audio_source: bytes | IO[bytes],
    filename: str,
    content_type: str,
    model: str | None = None,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    cleanup_tasks: AsyncTaskSupervisor | None = None,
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
    terms = vocabulary_terms(custom_vocab, limit=100)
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

    async with AsyncExitStack() as cleanup:
        report_progress(on_progress, "Uploading audio...")
        if audio_size < 0 and not isinstance(audio_source, bytes):
            # Register the spool for cleanup before delivering a pending cancellation.
            (spooled_source, audio_size), pending_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(_spool_gemini_audio_source, audio_source)
            )
            cleanup.push_async_callback(to_thread_cancellation_barrier, spooled_source.close)
            if pending_cancel is not None:
                raise pending_cancel
            audio_source = spooled_source
            if not audio_size:
                return {}
        remember = await cleanup.enter_async_context(
            remote_copy(
                session,
                cleanup_tasks,
                name="gemini_cleanup",
                delete=lambda name: _delete_gemini_file(session=session, api_key=api_key, file_name=name),
            )
        )
        file_info = await _upload_gemini_file(
            session=session,
            api_key=api_key,
            audio_source=audio_source,
            audio_size=audio_size,
            filename=filename,
            content_type=mime_type,
            on_uploaded=remember,
        )
        report_progress(on_progress, "Processing uploaded audio...")
        file_info = await _wait_for_gemini_file_active(
            session=session,
            api_key=api_key,
            file_info=file_info,
            timeout_secs=timeout_secs,
        )
        file_uri = str(file_info.get("uri") or "").strip()
        if not file_uri:
            raise RuntimeError("Gemini file upload response did not include a file URI.")

        report_progress(on_progress, "Processing transcription...")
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


async def transcribe_with_openai_audio_transcription(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | IO[bytes],
    filename: str,
    content_type: str,
    model: str,
    language: Language | str | None,
    custom_vocab: str = "",
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
) -> dict[str, Any]:
    report_progress(on_progress, "Uploading audio...")
    report_progress(on_progress, "Processing transcription...")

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
    prompt = ", ".join(vocabulary_terms(custom_vocab, limit=200))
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
    audio_source: bytes | IO[bytes],
    filename: str,
    content_type: str,
    model: str = OPENROUTER_MAI_TRANSCRIBE_MODEL,
    language: Language | str | None,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    request_word_timestamps: bool = False,
    before_request: Callable[[], Awaitable[None]] | None = None,
    on_unsent: Callable[[], Awaitable[None]] | None = None,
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
            if attempt and source_position is not None and not isinstance(audio_source, bytes):
                await to_thread_cancellation_barrier(audio_source.seek, source_position)
            report_progress(on_progress, "Preparing audio...")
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
            tracker = None
            response = None
            try:
                if pending_cancel is not None:
                    raise pending_cancel
                if error is not None and retry_deadline is not None and loop.time() >= retry_deadline:
                    raise error
                body.seek(0, os.SEEK_END)
                request_bytes = body.tell()
                body.seek(0)
                report_progress(on_progress, "Uploading audio...")
                report_progress(on_progress, "Processing transcription...")
                if before_request is not None:
                    # Local multipart spooling is still safely resumable. Place
                    # the durable acceptance fence immediately before HTTP.
                    await before_request()
                tracking: dict[str, Any] = {}
                if on_unsent is not None and hasattr(aiohttp, "UploadTracker"):
                    tracker = aiohttp.UploadTracker()
                    tracking["upload_tracker"] = tracker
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
                    **tracking,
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
            except aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError:
                # Only a failed initial connection proves the provider saw no body.
                # A redirect can fail to connect *after* a paid POST: aiohttp
                # resets bytes_written on each transport attempt.
                if (
                    on_unsent is not None
                    and response is None
                    and tracker is not None
                    and tracker.attempts == 1
                    and tracker.bytes_written == 0
                ):
                    await on_unsent()
                raise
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
            report_progress(on_progress, "Waiting before retrying transcription...")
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
    on_part_progress: PartProgressCallback | None = None,
    timeout_secs: float = 900.0,
    request_word_timestamps: bool | None = None,
    checkpoint: Any = None,
    prepared_audio: PreparedProviderAudio | None = None,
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
            report_progress(
                on_progress,
                f"Transcribing part {part.index} of {part.count}..."
                if part.count > 1 and not message.startswith("Waiting before retrying")
                else message,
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
                    on_unsent=(lambda: checkpoint.undo_unsent_start(part.index)) if checkpoint else None,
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
        on_part_progress=on_part_progress,
        checkpoint=checkpoint,
        # A split needs the measured MP3 duration. An intact dictation does not.
        prepared_audio=prepared_audio if prepared_audio and prepared_audio.byte_length <= max_audio_bytes else None,
        request_start_managed=True,
        timeout_secs=timeout_secs,
    )


def _speechmatics_words(results: object) -> Iterator[tuple[dict[str, Any], dict[str, Any], str]]:
    for item in records(results):
        alternative = first_record(item.get("alternatives"))
        text = str(alternative.get("content") or "").strip()
        if text:
            yield item, alternative, text


def _speechmatics_segments(results: object) -> Iterator[tuple[str | None, str]]:
    for item, alternative, text in _speechmatics_words(results):
        speaker = alternative.get("speaker")
        if speaker in (None, ""):
            speaker = item.get("speaker")
        yield (None if speaker in (None, "") else str(speaker).strip()), text


def speechmatics_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    results = payload.get("results")
    if prefer_speaker_labels:
        formatted = speaker_blocks(_speechmatics_segments(results))
        if formatted:
            return formatted

    transcript = payload.get("transcript")
    if isinstance(transcript, str):
        return transcript.strip()

    words: list[str] = []
    for item, _, text in _speechmatics_words(results):
        result_type = str(item.get("type") or "").lower()
        if result_type == "punctuation" and words:
            words[-1] += text
        elif result_type in {"word", "punctuation"}:
            words.append(text)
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
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as response:
            if response.status >= 300 and response.status != 404:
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
    audio_source: bytes | IO[bytes],
    filename: str,
    content_type: str,
    language: Language | str | None,
    language_is_frozen: bool = False,
    custom_vocab: str = "",
    diarize: bool = True,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    poll_interval_secs: float | None = None,
    base_url: str | None = None,
    raw_transport: Callable[..., Any] | None = None,
    on_response_complete: Callable[[], None] | None = None,
    audio_preparation_implementation: str | None = None,
    cleanup_tasks: AsyncTaskSupervisor | None = None,
) -> dict[str, Any]:
    base_url = str(
        base_url
        or os.getenv(
            "SCRIBER_SPEECHMATICS_BATCH_BASE_URL",
            SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
        )
    ).rstrip("/")
    selected = speechmatics_language(language, frozen=language_is_frozen)
    # Enhanced Batch identifies the language in the original job. No probe
    # upload, candidate list or English fallback is required.
    language_code = selected if selected in SPEECHMATICS_LANGUAGE_PACKS else provider_language_code(selected) or "auto"
    transcription_config: dict[str, Any] = {
        "language": language_code,
        "operating_point": "enhanced",
    }
    terms = vocabulary_terms(custom_vocab, limit=1000)
    if terms:
        transcription_config["additional_vocab"] = [{"content": term} for term in terms]
    if diarize:
        transcription_config["diarization"] = "speaker"
    config = {"type": "transcription", "transcription_config": transcription_config}

    if raw_transport is not None:
        report_progress(on_progress, "Uploading audio...")
        report_progress(on_progress, "Processing transcription...")
        payload = await raw_transport(
            session=session,
            base_url=base_url,
            api_key=api_key,
            audio_source=audio_source,
            filename=filename,
            content_type=content_type,
            config=config,
            timeout_secs=timeout_secs,
            poll_interval_secs=1.0 if poll_interval_secs is None else poll_interval_secs,
            audio_preparation_implementation=(audio_preparation_implementation),
        )
        if not isinstance(payload, dict):
            raise RuntimeError("Speechmatics batch transport returned invalid JSON-v2")
        report_progress(on_progress, "Retrieving transcript...")
        if on_response_complete is not None:
            on_response_complete()
        return payload

    form = aiohttp.FormData()
    form.add_field("config", json.dumps(config), content_type="application/json")
    form.add_field("data_file", audio_source, filename=filename, content_type=content_type)

    report_progress(on_progress, "Uploading audio...")
    async with remote_copy(
        session,
        cleanup_tasks,
        name="speechmatics_cleanup",
        delete=lambda identifier: _delete_speechmatics_job(
            session=session, base_url=base_url, api_key=api_key, job_id=identifier
        ),
    ) as remember:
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
            job_id = remember(start_payload.get("id") or (start_payload.get("job") or {}).get("id"))

        if not job_id:
            raise provider_transport_error(
                "speechmatics",
                "batch_job_response",
                code="missing_job_id",
            )

        report_progress(on_progress, "Processing transcription...")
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
            await asyncio.sleep(job_poll_delay(asyncio.get_running_loop().time() - started_at, poll_interval_secs))

        report_progress(on_progress, "Retrieving transcript...")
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


from src.cloud_async_processors import (  # noqa: E402, F401
    DeepgramAsyncProcessor,
    GeminiAsyncProcessor,
    GladiaAsyncProcessor,
    OpenAIAsyncProcessor,
    OpenRouterSTTProcessor,
    SpeechmaticsAsyncProcessor,
)
