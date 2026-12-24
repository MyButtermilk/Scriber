"""Smallest AI Pulse STT services for realtime and async transcription."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import IO, Any, BinaryIO
from urllib.parse import urlencode

import aiohttp
from aiohttp import WSMsgType
from loguru import logger
from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InterimTranscriptionFrame,
    StartFrame,
    StopFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from src.audio_prepare import prepare_provider_wav_stream
from src.buffered_stt import BufferedWavProcessor
from src.core.provider_errors import provider_transport_error, provider_user_error
from src.core.provider_text import format_utterances, transcript_text, vocabulary_terms
from src.runtime.http_response import read_response_text_limited
from src.runtime.provider_progress import report_progress
from src.runtime.remote_cleanup import close_transport_in_background
from src.runtime.task_supervisor import AsyncTaskSupervisor

_SMALLEST_PULSE_HTTP_URL = "https://api.smallest.ai/waves/v1/pulse/get_text"
_SMALLEST_PULSE_WS_URL = "wss://api.smallest.ai/waves/v1/pulse/get_text"
_BROKEN_CLOSE_DRAIN_SECONDS = 1.0
_SMALLEST_DEFAULT_LANGUAGE = "multi-eu"
_MAX_KEYWORDS = 100


def smallest_language_code(language: Language | str | None) -> str:
    if not language:
        return _SMALLEST_DEFAULT_LANGUAGE
    raw = str(language.value if isinstance(language, Language) else language).strip().lower()
    if not raw or raw == "auto":
        return _SMALLEST_DEFAULT_LANGUAGE
    if raw.startswith("multi"):
        return raw
    return raw.replace("_", "-").split("-", 1)[0]


def _bool_param(value: bool) -> str:
    return "true" if value else "false"


def _keywords_from_vocab(custom_vocab: str) -> str:
    return ",".join(vocabulary_terms(custom_vocab, limit=_MAX_KEYWORDS))


def format_smallest_utterances_to_scriber_text(utterances: list[dict[str, Any]]) -> str:
    return format_utterances(utterances, transcript_fallback=True)


def smallest_transcript_payload_to_text(
    payload: dict[str, Any],
    *,
    prefer_speaker_labels: bool,
) -> str:
    return transcript_text(
        payload,
        prefer_speaker_labels=prefer_speaker_labels,
        formatter=format_smallest_utterances_to_scriber_text,
        text_fields=("transcription", "transcript", "text"),
    )


async def transcribe_with_smallest_pre_recorded(
    *,
    session: aiohttp.ClientSession,
    api_key: str,
    audio_source: bytes | BinaryIO,
    language: Language | str | None,
    word_timestamps: bool = False,
    diarize: bool = False,
    gender_detection: bool = False,
    emotion_detection: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
) -> dict[str, Any]:
    """Transcribe complete audio with Smallest AI Pulse pre-recorded REST API."""
    params = {
        "language": smallest_language_code(language),
        "word_timestamps": _bool_param(word_timestamps),
        "diarize": _bool_param(diarize),
        "gender_detection": _bool_param(gender_detection),
        "emotion_detection": _bool_param(emotion_detection),
        "format": "true",
        "punctuate": "true",
        "capitalize": "true",
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/octet-stream",
    }

    report_progress(on_progress, "Uploading audio...")
    report_progress(on_progress, "Processing transcription...")
    async with session.post(
        _SMALLEST_PULSE_HTTP_URL,
        params=params,
        data=audio_source,
        headers=headers,
        timeout=aiohttp.ClientTimeout(total=timeout_secs),
    ) as resp:
        raw = await read_response_text_limited(resp, 64 * 1024 * 1024)
        if resp.status >= 400:
            raise provider_transport_error(
                "smallest",
                "transcription",
                status=resp.status,
                response_body=raw,
            )

    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except Exception:
        return {"transcription": raw}
    if not isinstance(payload, dict):
        return {}
    status = str(payload.get("status") or "").strip().lower()
    if status and status != "success":
        raise provider_transport_error(
            "smallest",
            "transcription",
            code=status,
        )
    return payload


class SmallestAsyncProcessor(BufferedWavProcessor):
    """Buffered STT via Smallest AI Pulse pre-recorded API."""

    provider_name = "smallest"

    def __init__(
        self,
        *,
        api_key: str,
        language: Language | str = "auto",
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        diarize: bool = False,
    ) -> None:
        super().__init__(session=session, on_progress=on_progress)
        self._diarize = bool(diarize)
        self._api_key = api_key
        self._language = language or "auto"

    async def _transcribe_wav(self, wav_source: IO[bytes]) -> str:
        async with (
            prepare_provider_wav_stream(
                wav_source, provider="smallest_async", model="pulse", captured_mp3=self._captured_mp3
            ) as (audio_source, _prepared),
            self._client() as session,
        ):
            payload = await transcribe_with_smallest_pre_recorded(
                session=session,
                api_key=self._api_key,
                audio_source=audio_source,
                language=self._language,
                word_timestamps=self._diarize,
                diarize=self._diarize,
                on_progress=self._on_progress,
                timeout_secs=900.0,
            )

        return smallest_transcript_payload_to_text(
            payload,
            prefer_speaker_labels=self._diarize,
        )


class SmallestRealtimeSTTService(FrameProcessor):
    """Realtime STT via Smallest AI Pulse WebSocket API."""

    def __init__(
        self,
        *,
        api_key: str,
        language: Language | str = "auto",
        custom_vocab: str = "",
        aiohttp_session: aiohttp.ClientSession | None = None,
        sample_rate: int = 16000,
        encoding: str = "linear16",
    ) -> None:
        super().__init__()
        self._api_key = api_key
        self._language = language or "auto"
        self._custom_vocab = custom_vocab or ""
        self._session = aiohttp_session
        self._owned_session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._receive_task: asyncio.Task | None = None
        self._sample_rate = int(sample_rate or 16000)
        self._encoding = encoding
        self._close_sent = False
        self._connect_failed = False
        self._unconfirmed_speech = False
        self._lost_speech = False
        self._audio_since_final = False
        self._cleanup_tasks: AsyncTaskSupervisor | None = None

    def prepare_for_dictation(self, *, cleanup_tasks: AsyncTaskSupervisor | None = None) -> None:
        self._cleanup_tasks = cleanup_tasks

    def _ws_url(self) -> str:
        params = {
            "language": smallest_language_code(self._language),
            "encoding": self._encoding,
            "sample_rate": str(self._sample_rate),
            "word_timestamps": "false",
            "sentence_timestamps": "false",
            "format": "true",
            "punctuate": "true",
            "capitalize": "true",
        }
        keywords = _keywords_from_vocab(self._custom_vocab)
        if keywords:
            params["keywords"] = keywords
        return f"{_SMALLEST_PULSE_WS_URL}?{urlencode(params)}"

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session:
            return self._session
        if not self._owned_session or self._owned_session.closed:
            self._owned_session = aiohttp.ClientSession()
        return self._owned_session

    async def _ensure_connected(self, direction: FrameDirection) -> bool:
        if self._ws and not self._ws.closed:
            return True
        if self._connect_failed:
            return False
        if self._unconfirmed_speech:
            # Keep recording over the new connection and report the loss at stop.
            logger.warning("Smallest AI realtime connection closed before it confirmed the last words")
            self._unconfirmed_speech = False
            self._lost_speech = True

        try:
            session = await self._get_session()
            self._ws = await session.ws_connect(
                self._ws_url(),
                headers={"Authorization": f"Bearer {self._api_key}"},
                heartbeat=20,
                timeout=aiohttp.ClientWSTimeout(ws_close=30),
            )
            self._close_sent = False
            self._receive_task = asyncio.create_task(
                self._receive_responses(direction),
                name="smallest_realtime_receive",
            )
            logger.info("Smallest AI realtime websocket connected")
            return True
        except Exception as exc:
            self._connect_failed = True
            info = provider_user_error("smallest", exc)
            logger.error(
                "Smallest AI realtime websocket connection failed (error_type={}, code={})",
                type(exc).__name__,
                info.code or "unknown",
            )
            await self.push_frame(
                ErrorFrame(error=f"smallest realtime connection error: {info.message}"),
                direction,
            )
            return False

    async def _receive_responses(self, direction: FrameDirection) -> None:
        ws = self._ws
        if not ws:
            return
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    if await self._handle_response(msg.data, direction):
                        break
                elif msg.type == WSMsgType.BINARY:
                    if await self._handle_response(msg.data.decode("utf-8", errors="replace"), direction):
                        break
                elif msg.type == WSMsgType.ERROR:
                    raise RuntimeError(str(ws.exception() or "websocket error"))
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            info = provider_user_error("smallest", exc)
            logger.error(
                "Smallest AI realtime receive failed (error_type={}, code={})",
                type(exc).__name__,
                info.code or "unknown",
            )
            await self.push_frame(
                ErrorFrame(error=f"smallest realtime error: {info.message}"),
                direction,
            )

    async def _handle_response(self, raw: str, direction: FrameDirection) -> bool:
        try:
            payload = json.loads(raw)
        except Exception:
            logger.debug(
                "Smallest AI realtime returned non-JSON message (response_bytes={})",
                len(raw.encode("utf-8", errors="replace")),
            )
            return False
        if not isinstance(payload, dict):
            return False

        status = str(payload.get("status") or "").strip().lower()
        if status and status != "success":
            info = provider_user_error(
                "smallest",
                provider_transport_error(
                    "smallest",
                    "realtime",
                    code=status,
                ),
            )
            await self.push_frame(
                ErrorFrame(error=f"smallest realtime error: {info.message}"),
                direction,
            )
            return False

        text = str(payload.get("transcript") or payload.get("transcription") or "").strip()
        if payload.get("is_final") or payload.get("is_last"):
            self._unconfirmed_speech = self._audio_since_final = False
        elif text:
            self._unconfirmed_speech = True
        if text:
            frame_cls = (
                TranscriptionFrame if payload.get("is_final") or payload.get("is_last") else InterimTranscriptionFrame
            )
            await self.push_frame(
                frame_cls(
                    text=text,
                    user_id="user",
                    timestamp=time_now_iso8601(),
                    result=payload,
                ),
                direction,
            )

        if payload.get("is_last"):
            self._close_sent = True
            return True
        return False

    async def _close_stream(self, direction: FrameDirection, *, wait_for_last: bool) -> None:
        ws = self._ws
        if ws and not ws.closed and not self._close_sent:
            try:
                await ws.send_str(json.dumps({"type": "close_stream"}))
                self._close_sent = True
            except Exception as exc:
                logger.debug(
                    "Smallest AI close_stream warning (error_type={})",
                    type(exc).__name__,
                )

        task = self._receive_task
        if wait_for_last and task and not task.done():
            # A connection that no longer sends can still hold the last answer.
            timeout = 15.0 if self._close_sent else _BROKEN_CLOSE_DRAIN_SECONDS
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            except TimeoutError:
                logger.warning("Timed out waiting for Smallest AI final realtime transcript")
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug(
                    "Smallest AI receive task warning (error_type={})",
                    type(exc).__name__,
                )
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._receive_task = None
        if ws and not self._close_sent and self._audio_since_final:
            self._lost_speech = True

        ws, self._ws = self._ws, None
        owned_session, self._owned_session = self._owned_session, None

        async def _close_handles() -> None:
            try:
                if ws and not ws.closed:
                    await ws.close()
            finally:
                if owned_session and not owned_session.closed:
                    await owned_session.close()

        if (ws and not ws.closed) or (owned_session and not owned_session.closed):
            await close_transport_in_background(
                _close_handles,
                self._cleanup_tasks,
                name="smallest_realtime_ws_close",
            )

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)

        if isinstance(frame, StartFrame):
            await self._ensure_connected(direction)
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, AudioRawFrame):
            if getattr(frame, "sample_rate", None) and not self._ws:
                self._sample_rate = int(frame.sample_rate or self._sample_rate)
            if frame.audio and await self._ensure_connected(direction):
                try:
                    self._audio_since_final = True
                    await self._ws.send_bytes(frame.audio)  # type: ignore[union-attr]
                except Exception as exc:
                    info = provider_user_error("smallest", exc)
                    logger.error(
                        "Smallest AI realtime send failed (error_type={}, code={})",
                        type(exc).__name__,
                        info.code or "unknown",
                    )
                    await self.push_frame(
                        ErrorFrame(error=f"smallest realtime send error: {info.message}"),
                        direction,
                    )
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (EndFrame, StopFrame, CancelFrame)):
            await self._close_stream(direction, wait_for_last=not isinstance(frame, CancelFrame))
            if (self._unconfirmed_speech or self._lost_speech) and not isinstance(frame, CancelFrame):
                self._unconfirmed_speech = self._lost_speech = False
                await self.push_frame(
                    ErrorFrame(error="smallest realtime error: some spoken words were not confirmed by the provider"),
                    direction,
                )
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)
