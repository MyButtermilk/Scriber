"""AssemblyAI pre-recorded async transcription helpers and processor."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import IO, Any, BinaryIO

import aiohttp
from loguru import logger

from src.audio_prepare import prepare_provider_wav_stream
from src.buffered_stt import BufferedWavProcessor
from src.core.provider_errors import (
    parse_provider_json_response,
    provider_transport_error,
)
from src.core.provider_text import format_utterances, transcript_text, vocabulary_terms
from src.runtime.http_response import read_response_text_limited
from src.runtime.provider_progress import get_accepted_job, report_progress
from src.runtime.remote_cleanup import remote_copy
from src.runtime.task_supervisor import AsyncTaskSupervisor

_ASSEMBLYAI_BASE_URL = "https://api.assemblyai.com/v2"
DEFAULT_ASSEMBLYAI_MODEL = "assemblyai-stt-3-7"
DEFAULT_ASSEMBLYAI_UNIVERSAL_35_PRO_MODEL = DEFAULT_ASSEMBLYAI_MODEL
# Official 32-language set supported by AssemblyAI-STT-3.7 (batch & streaming).
_ASSEMBLYAI_SUPPORTED_LANGUAGES = {
    "af",
    "ar",
    "ca",
    "da",
    "de",
    "en",
    "es",
    "et",
    "fa",
    "fi",
    "fr",
    "gl",
    "he",
    "hi",
    "it",
    "ja",
    "ko",
    "mr",
    "nl",
    "nn",
    "no",
    "pt",
    "ro",
    "ru",
    "sv",
    "tr",
    "ur",
    "vi",
    "xh",
    "yue",
    "zh",
    "zu",
}
_ASSEMBLYAI_U35_SUPPORTED_LANGUAGES = _ASSEMBLYAI_SUPPORTED_LANGUAGES
_MAX_KEYTERMS = 1000
_MAX_KEYTERM_WORDS = 6


def build_keyterms_from_vocab(custom_vocab: str, *, limit: int = _MAX_KEYTERMS) -> list[str]:
    """Convert comma/newline separated custom vocab into AssemblyAI keyterms."""
    return vocabulary_terms(custom_vocab, limit=min(limit, _MAX_KEYTERMS), max_words=_MAX_KEYTERM_WORDS)


def assemblyai_universal_35_language_code(config_lang: str | None) -> str | None:
    lang = (config_lang or "").strip().lower()
    if not lang or lang == "auto":
        return None

    lang_base = lang.replace("_", "-").split("-", 1)[0]
    if lang_base in _ASSEMBLYAI_U35_SUPPORTED_LANGUAGES:
        return lang_base

    logger.warning(
        f"AssemblyAI Universal-3.5-Pro does not support manual language '{lang}'; "
        "falling back to language_detection=true"
    )
    return None


def build_u3pro_language_fields(config_lang: str | None) -> dict[str, Any]:
    """Build language fields for Universal-3.5-Pro payloads.

    Rules:
    - auto/empty -> language_detection=True
    - supported manual language -> language_code=<lang>
    - unsupported manual language -> language_detection=True
    """
    lang_code = assemblyai_universal_35_language_code(config_lang)
    if lang_code:
        return {"language_code": lang_code}
    return {"language_detection": True}


def format_assemblyai_utterances_to_scriber_text(utterances: list[dict[str, Any]]) -> str:
    return format_utterances(utterances, unknown_speaker="_unknown")


def assemblyai_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    return transcript_text(
        payload,
        prefer_speaker_labels=prefer_speaker_labels,
        formatter=format_assemblyai_utterances_to_scriber_text,
    )


async def transcribe_with_assemblyai_pre_recorded(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    language: str | None,
    custom_vocab: str = "",
    speaker_labels: bool = False,
    model: str = DEFAULT_ASSEMBLYAI_UNIVERSAL_35_PRO_MODEL,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    upload_timeout_secs: float | None = None,
    cleanup_tasks: AsyncTaskSupervisor | None = None,
) -> dict[str, Any]:
    """Upload + transcribe with AssemblyAI Universal-3.5-Pro pre-recorded API."""
    headers = {"authorization": api_key}
    async with remote_copy(
        session,
        cleanup_tasks,
        name="assemblyai_cleanup",
        delete=lambda identifier: _delete_assemblyai_transcript(session, headers, identifier),
    ) as remember:
        report_progress(on_progress, "Uploading audio...")
        # Short/default jobs retain the historical five-minute upload budget. Long
        # file and Meeting routes pass their separately calculated upload budget so
        # a valid multi-hundred-megabyte track is not cut off before processing.
        upload_timeout = (
            min(max(30.0, float(upload_timeout_secs)), 3_600.0)
            if upload_timeout_secs is not None
            else min(max(30.0, timeout_secs * 0.4), 300.0)
        )
        async with session.post(
            f"{_ASSEMBLYAI_BASE_URL}/upload",
            data=audio_source,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=upload_timeout),
        ) as upload_resp:
            raw = await read_response_text_limited(upload_resp, 64 * 1024 * 1024)
            if upload_resp.status not in (200, 201):
                raise provider_transport_error(
                    "assemblyai",
                    "upload",
                    status=upload_resp.status,
                    response_body=raw,
                )
            upload_payload = parse_provider_json_response(
                "assemblyai",
                "upload_response",
                raw,
                empty_value={},
            )

        upload_url = str(upload_payload.get("upload_url") or "").strip()
        if not upload_url:
            raise provider_transport_error(
                "assemblyai",
                "upload_response",
                code="missing_upload_url",
            )

        submit_payload: dict[str, Any] = {
            "audio_url": upload_url,
            "speech_models": [model or DEFAULT_ASSEMBLYAI_UNIVERSAL_35_PRO_MODEL],
            "speaker_labels": bool(speaker_labels),
        }
        submit_payload.update(build_u3pro_language_fields(language))
        keyterms = build_keyterms_from_vocab(custom_vocab)
        if keyterms:
            submit_payload["keyterms_prompt"] = keyterms
        elif str(custom_vocab or "").strip():
            logger.warning("AssemblyAI keyterms_prompt omitted because no valid keyterms remained after sanitization")

        report_progress(on_progress, "Processing transcription...")
        async with session.post(
            f"{_ASSEMBLYAI_BASE_URL}/transcript",
            json=submit_payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=60),
        ) as submit_resp:
            raw = await read_response_text_limited(submit_resp, 64 * 1024 * 1024)
            if submit_resp.status not in (200, 201):
                raise provider_transport_error(
                    "assemblyai",
                    "transcript_submit",
                    status=submit_resp.status,
                    response_body=raw,
                )
            submit_data = parse_provider_json_response(
                "assemblyai",
                "transcript_submit_response",
                raw,
                empty_value={},
            )
            transcript_id = remember(submit_data.get("id"))

        if not transcript_id:
            raise provider_transport_error(
                "assemblyai",
                "transcript_submit_response",
                code="missing_transcript_id",
            )

        done_statuses = {"completed", "done", "succeeded", "success"}
        error_statuses = {"error", "failed", "canceled", "cancelled"}
        poll_start = asyncio.get_running_loop().time()
        poll_delay = 0.75

        async def read_status(poll_resp: Any) -> Any:
            raw = await read_response_text_limited(poll_resp, 64 * 1024 * 1024)
            if poll_resp.status not in (200, 201):
                raise provider_transport_error(
                    "assemblyai",
                    "transcript_poll",
                    status=poll_resp.status,
                    response_body=raw,
                )
            return parse_provider_json_response(
                "assemblyai",
                "transcript_poll_response",
                raw,
                empty_value={},
            )

        while True:
            elapsed = asyncio.get_running_loop().time() - poll_start
            if elapsed > timeout_secs:
                raise TimeoutError("AssemblyAI transcription timed out")

            poll_payload = await get_accepted_job(
                session,
                f"{_ASSEMBLYAI_BASE_URL}/transcript/{transcript_id}",
                read=read_status,
                deadline=poll_start + timeout_secs,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=20),
            )

            status = str(poll_payload.get("status") or "").lower()
            if status in done_statuses:
                report_progress(on_progress, "Retrieving transcript...")
                return poll_payload if isinstance(poll_payload, dict) else {}
            if status in error_statuses:
                raise provider_transport_error(
                    "assemblyai",
                    "transcription",
                    code=status or "provider_error",
                )

            if elapsed >= 120:
                poll_delay = 5.0
            elif elapsed >= 30:
                poll_delay = 2.0
            else:
                poll_delay = 0.75
            await asyncio.sleep(poll_delay)


async def _delete_assemblyai_transcript(
    session: aiohttp.ClientSession,
    headers: dict[str, str],
    transcript_id: str,
) -> None:
    """Best-effort cleanup of provider-side transcript data."""
    try:
        async with session.delete(
            f"{_ASSEMBLYAI_BASE_URL}/transcript/{transcript_id}",
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as response:
            if response.status not in (200, 202, 204, 404):
                logger.warning(
                    "AssemblyAI transcript cleanup failed for status {}",
                    response.status,
                )
    except asyncio.CancelledError:
        # Cleanup must not turn task cancellation into a successful result.
        raise
    except Exception as exc:
        logger.warning("AssemblyAI transcript cleanup failed: {}", type(exc).__name__)


class AssemblyAIUniversal35ProAsyncProcessor(BufferedWavProcessor):
    """Buffered async STT via AssemblyAI Universal-3.5-Pro pre-recorded API."""

    provider_name = "assemblyai"

    def __init__(
        self,
        *,
        api_key: str,
        language: str = "auto",
        custom_vocab: str = "",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        speaker_labels: bool = False,
        model: str = DEFAULT_ASSEMBLYAI_UNIVERSAL_35_PRO_MODEL,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress)
        self._speaker_labels = bool(speaker_labels)
        self._api_key = api_key
        self._language = language or "auto"
        self._custom_vocab = custom_vocab or ""
        self._model = model or DEFAULT_ASSEMBLYAI_UNIVERSAL_35_PRO_MODEL

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        async with (
            prepare_provider_wav_stream(
                wav_source, provider="assemblyai", model=self._model, captured_mp3=self._captured_mp3
            ) as (audio_source, _prepared),
            self._client() as session,
        ):
            payload = await transcribe_with_assemblyai_pre_recorded(
                session=session,
                api_key=self._api_key,
                audio_source=audio_source,
                language=self._language,
                custom_vocab=self._custom_vocab,
                speaker_labels=self._speaker_labels,
                model=self._model,
                on_progress=self._on_progress,
                timeout_secs=900.0,
                cleanup_tasks=self._cleanup_tasks,
            )

        return assemblyai_transcript_payload_to_text(
            payload,
            prefer_speaker_labels=self._speaker_labels,
        )


AssemblyAIUniversal3ProAsyncProcessor = AssemblyAIUniversal35ProAsyncProcessor
