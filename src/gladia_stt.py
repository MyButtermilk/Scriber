"""Gladia pre-recorded transcription helpers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any, BinaryIO

import aiohttp
from loguru import logger
from pipecat.transcriptions.language import Language

from src.core.provider_errors import provider_transport_error
from src.core.provider_text import format_utterances, transcript_text
from src.runtime.http_response import read_response_text_limited
from src.runtime.provider_progress import get_accepted_job, job_poll_delay, report_progress
from src.runtime.remote_cleanup import remote_copy
from src.runtime.task_supervisor import AsyncTaskSupervisor

_GLADIA_BASE_URL = "https://api.gladia.io/v2"


def provider_language_code(language: Language | str | None) -> str:
    if not language:
        return ""
    raw = str(language.value if isinstance(language, Language) else language).strip().lower()
    if not raw or raw == "auto":
        return ""
    return raw.replace("_", "-").split("-", 1)[0]


def _gladia_headers(api_key: str) -> dict[str, str]:
    return {"x-gladia-key": api_key}


def _parse_gladia_object(raw: str, operation: str) -> dict[str, Any]:
    if not raw:
        return {}
    invalid_json = False
    try:
        payload = json.loads(raw)
    except TypeError, ValueError:
        payload = None
        invalid_json = True
    if invalid_json:
        error = provider_transport_error(
            "gladia",
            operation,
            response_body=raw,
        )
        raw = ""
        raise error
    if not isinstance(payload, dict):
        error = provider_transport_error(
            "gladia",
            operation,
            response_body=raw,
        )
        raw = ""
        raise error
    return payload


def _build_pre_recorded_payload(
    *,
    audio_url: str,
    language: Language | str | None,
    custom_vocab: str,
    diarize: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "audio_url": audio_url,
        "diarization": bool(diarize),
        "subtitles": False,
        "callback": False,
    }

    language_code = provider_language_code(language)
    if language_code:
        payload["language_config"] = {
            "languages": [language_code],
            "code_switching": False,
        }

    terms = [" ".join(term.strip().split()) for term in str(custom_vocab or "").replace("\n", ",").split(",")]
    terms = [term for term in terms if term]
    if terms:
        payload["custom_vocabulary"] = True
        payload["custom_vocabulary_config"] = {"vocabulary": terms[:1000]}

    return payload


def format_gladia_utterances_to_scriber_text(utterances: list[dict[str, Any]]) -> str:
    return format_utterances(utterances, strip_speaker=False)


def gladia_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    result = payload.get("result")
    transcription = result.get("transcription") if isinstance(result, dict) else None
    if not isinstance(transcription, dict):
        return ""
    return transcript_text(
        transcription,
        prefer_speaker_labels=prefer_speaker_labels,
        formatter=format_gladia_utterances_to_scriber_text,
        text_fields=("full_transcript",),
    )


async def _delete_gladia_job(session: aiohttp.ClientSession, headers: dict[str, str], job_id: str) -> None:
    try:
        async with session.delete(
            f"{_GLADIA_BASE_URL}/pre-recorded/{job_id}",
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as response:
            if response.status not in (200, 202, 204, 404):
                logger.debug(
                    "Gladia provider-side cleanup returned status {}",
                    response.status,
                )
    except Exception as exc:
        logger.debug(
            "Gladia provider-side cleanup failed (error_type={})",
            type(exc).__name__,
        )


async def transcribe_with_gladia_pre_recorded(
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
    poll_interval_secs: float | None = None,
    cleanup_tasks: AsyncTaskSupervisor | None = None,
) -> dict[str, Any]:
    """Transcribe complete audio with Gladia's pre-recorded REST API."""
    headers = _gladia_headers(api_key)
    async with remote_copy(
        session,
        cleanup_tasks,
        name="gladia_cleanup",
        delete=lambda identifier: _delete_gladia_job(session, headers, identifier),
    ) as remember:
        report_progress(on_progress, "Uploading audio...")

        form = aiohttp.FormData()
        form.add_field(
            "audio",
            audio_source,
            filename=filename,
            content_type=content_type,
        )
        async with session.post(
            f"{_GLADIA_BASE_URL}/upload",
            data=form,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=min(timeout_secs, 300.0)),
        ) as response:
            raw = await read_response_text_limited(response, 64 * 1024 * 1024)
            if response.status >= 400:
                raise provider_transport_error(
                    "gladia",
                    "upload",
                    status=response.status,
                    response_body=raw,
                )
            upload_payload = _parse_gladia_object(raw, "upload response")

        audio_url = str(upload_payload.get("audio_url") or "").strip()
        if not audio_url:
            raise provider_transport_error("gladia", "upload response")

        report_progress(on_progress, "Processing transcription...")
        submit_payload = _build_pre_recorded_payload(
            audio_url=audio_url,
            language=language,
            custom_vocab=custom_vocab,
            diarize=diarize,
        )
        async with session.post(
            f"{_GLADIA_BASE_URL}/pre-recorded",
            json=submit_payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as response:
            raw = await read_response_text_limited(response, 64 * 1024 * 1024)
            if response.status >= 400:
                raise provider_transport_error(
                    "gladia",
                    "transcription start",
                    status=response.status,
                    response_body=raw,
                )
            start_payload = _parse_gladia_object(raw, "transcription start response")
            job_id = remember(start_payload.get("id"))

        if not job_id:
            raise provider_transport_error("gladia", "transcription start response")

        done_statuses = {"done", "completed", "success", "succeeded"}
        pending_statuses = {"queued", "processing", "running", "pending", "pre-recorded"}
        started_at = asyncio.get_running_loop().time()

        async def read_status(response: Any) -> dict[str, Any]:
            raw = await read_response_text_limited(response, 64 * 1024 * 1024)
            if response.status >= 400:
                raise provider_transport_error(
                    "gladia",
                    "transcription status",
                    status=response.status,
                    response_body=raw,
                )
            return _parse_gladia_object(raw, "transcription status response")

        while True:
            if asyncio.get_running_loop().time() - started_at > timeout_secs:
                raise TimeoutError("Gladia transcription timed out")

            status_payload = await get_accepted_job(
                session,
                f"{_GLADIA_BASE_URL}/pre-recorded/{job_id}",
                read=read_status,
                deadline=started_at + timeout_secs,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=30),
            )

            status = str(status_payload.get("status") or "").strip().lower()
            error_code = status_payload.get("error_code")
            if error_code not in (None, "", 0):
                raise provider_transport_error(
                    "gladia",
                    "transcription",
                    code=str(error_code),
                )
            if status in done_statuses or (status_payload.get("completed_at") and status_payload.get("result")):
                report_progress(on_progress, "Retrieving transcript...")
                return status_payload
            if status and status not in pending_statuses:
                raise provider_transport_error(
                    "gladia",
                    "transcription",
                    code=status,
                )

            await asyncio.sleep(job_poll_delay(asyncio.get_running_loop().time() - started_at, poll_interval_secs))
