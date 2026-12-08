"""Pipecat FrameProcessors and provider-specific STT service wrappers."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import io
import math
import os
import sys
import tempfile
import time
import wave
from collections.abc import Callable
from typing import Any, BinaryIO

import aiohttp
import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    StartFrame,
    StopFrame,
    SystemFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from src.config import Config
from src.core.provider_errors import provider_transport_error, provider_user_error
from src.pipeline_analyzers import LIVE_STT_STOP_END_FRAME_FINALIZES
from src.runtime.audio_spool import append_pcm_frame, close_pcm_spool, create_pcm_spool, pcm_stream_to_wav
from src.runtime.subprocess_utils import hidden_subprocess_kwargs
from src.soniox_region import soniox_rest_api_base_url

LANGUAGE_MAP = {
    "auto": None,
    "en": Language.EN,
    "de": Language.DE,
    "fr": Language.FR,
    "es": Language.ES,
    "it": Language.IT,
    "pt": Language.PT,
    "nl": Language.NL,
}

_FILE_COMMIT_MIN_SEGMENT_SECONDS = 20.0
_FILE_COMMIT_MAX_SEGMENT_SECONDS = 30.0
_FILE_COMMIT_PAUSE_SECONDS = 0.2
_FILE_COMMIT_PAUSE_RATIO = 0.1
_FILE_COMMIT_SILENCE_RMS = 100.0
_FILE_COMMIT_MIN_TAIL_SECONDS = 0.25


def _pl() -> Any:
    return sys.modules["src.pipeline"]


async def _raise_soniox_status(response: Any, operation: str) -> None:
    await _pl()._raise_soniox_status(response, operation)


_SPEECHMATICS_FLUSH_MARKER = "ScriberSpeechmaticsFlushComplete"
_SPEECHMATICS_FLUSH_DRAIN_TIMEOUT_SECONDS = 2.0
_SPEECHMATICS_FLUSHING_SERVICE_CLASSES: dict[type, type] = {}


def _speechmatics_stop_flushing_service_class(base: type) -> type:
    """Return a Speechmatics service that delivers the open turn on EndFrame.

    Pipecat 1.14 cancels its message consumer and discards the queue before the
    SDK's ``disconnect()`` flushes the session, so the final segments of the
    turn still open at stop never become transcripts. A dictation stopped right
    after the last word, or a file ending in speech, lost that utterance.
    """
    cached = _SPEECHMATICS_FLUSHING_SERVICE_CLASSES.get(base)
    if cached is not None:
        return cached

    class ScriberSpeechmaticsSTTService(base):
        async def stop(self, frame):
            await self._flush_open_turn()
            await super().stop(frame)

        async def _handle_message(self, message):
            if message.get("message") == _SPEECHMATICS_FLUSH_MARKER:
                message["done"].set()
                return
            await super()._handle_message(message)

        async def _flush_open_turn(self) -> None:
            client = self._client
            consumer = self._stt_msg_task
            if client is None or consumer is None or consumer.done():
                return
            # A flushed session must not reconnect when its audio gate closes.
            self._closed = True
            await self._cancel_reconnect_task()
            # The SDK sends EndOfStream and waits (bounded) for EndOfTranscript;
            # the open turn's final segments arrive on the queue meanwhile.
            try:
                await client.disconnect()
            except Exception as exc:
                logger.warning("Speechmatics stop flush failed (error_type={})", type(exc).__name__)
                return
            # The consumer handles messages strictly in order, so reaching the
            # marker means every flushed segment has been pushed downstream.
            done = asyncio.Event()
            self._stt_msg_queue.put_nowait({"message": _SPEECHMATICS_FLUSH_MARKER, "done": done})
            try:
                await asyncio.wait_for(done.wait(), timeout=_SPEECHMATICS_FLUSH_DRAIN_TIMEOUT_SECONDS)
            except TimeoutError:
                logger.warning("Speechmatics final segments did not drain before stop")

    _SPEECHMATICS_FLUSHING_SERVICE_CLASSES[base] = ScriberSpeechmaticsSTTService
    return ScriberSpeechmaticsSTTService


_GOOGLE_END_OF_AUDIO = object()
# Google ends a streaming request after about five minutes of audio.
_GOOGLE_STREAM_ROTATION_SECONDS = 240.0
_GOOGLE_FINAL_RESULTS_TIMEOUT_SECONDS = 5.0
_GOOGLE_STOP_TIMEOUT_SECONDS = 10.0
_GOOGLE_FINALIZING_SERVICE_CLASSES: dict[type, type] = {}


def _google_finalizing_service_class(base: type, request_type: type) -> type:
    """Return a Google service that half-closes streams instead of dropping them.

    Pipecat 1.14 cancels its streaming task on EndFrame and abandons a stream at
    the four-minute rotation as soon as the next response arrives. Google still
    holds the open utterance as an interim result at both points, so the last
    words of a dictation or file, and those spoken across each rotation, were
    never finalized. Ending the request stream makes Google finalize the audio
    it received and then close the response stream.
    """
    cached = _GOOGLE_FINALIZING_SERVICE_CLASSES.get(base)
    if cached is not None:
        return cached

    class ScriberGoogleSTTService(base):
        # The request stream below decides rotation. Pipecat's response-side
        # cutoff would discard the finals of the stream being rotated.
        STREAMING_LIMIT = math.inf

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._audio_finished = False
            self._carried_audio: bytes | None = None
            self._open_request_stream: asyncio.Event | None = None

        async def _connect(self):
            self._audio_finished = False
            self._carried_audio = None
            await super()._connect()

        async def stop(self, frame):
            await self._finish_audio()
            await super().stop(frame)

        async def _finish_audio(self) -> None:
            task = self._streaming_task
            if task is None or task.done():
                return
            self._audio_finished = True
            # An idle stream loop has nothing to finalize and exits by itself.
            if (
                self._open_request_stream is not None
                or self._carried_audio is not None
                or not self._request_queue.empty()
            ):
                self._request_queue.put_nowait(_GOOGLE_END_OF_AUDIO)
            _done, pending = await asyncio.wait({task}, timeout=_GOOGLE_STOP_TIMEOUT_SECONDS)
            if pending:
                logger.warning("Google final results did not arrive before stop")

        async def _stream_audio(self):
            while True:
                if self._carried_audio is None and self._request_queue.empty():
                    if self._audio_finished:
                        return
                    await asyncio.sleep(0.01)
                    continue
                stream_closed = asyncio.Event()
                try:
                    responses = await self._client.streaming_recognize(requests=self._audio_requests(stream_closed))
                    await self._receive_results(responses, stream_closed)
                except Exception as exc:
                    await self.push_error(error_msg=f"Unknown error occurred: {exc}", exception=exc)
                    if self._audio_finished:
                        return
                    await asyncio.sleep(1)

        async def _audio_requests(self, stream_closed: asyncio.Event):
            opened_at = time.monotonic()
            sent_audio = False
            self._open_request_stream = stream_closed
            try:
                yield request_type(
                    recognizer=f"projects/{self._project_id}/locations/{self._location}/recognizers/_",
                    streaming_config=self._config,
                )
                while True:
                    if self._carried_audio is not None:
                        audio, self._carried_audio = self._carried_audio, None
                    else:
                        audio = await self._request_queue.get()
                        self._request_queue.task_done()
                    if audio is _GOOGLE_END_OF_AUDIO:
                        return
                    if sent_audio and time.monotonic() - opened_at > _pl()._GOOGLE_STREAM_ROTATION_SECONDS:
                        # The next stream starts with this chunk, keeping order.
                        self._carried_audio = audio
                        return
                    sent_audio = True
                    yield request_type(audio=audio)
            finally:
                if self._open_request_stream is stream_closed:
                    self._open_request_stream = None
                stream_closed.set()

        async def _receive_results(self, responses, stream_closed: asyncio.Event) -> None:
            receiving = asyncio.ensure_future(self._process_responses(responses))
            closing = asyncio.ensure_future(stream_closed.wait())
            try:
                await asyncio.wait({receiving, closing}, return_when=asyncio.FIRST_COMPLETED)
                if not receiving.done():
                    # The request stream ended; Google now finalizes the audio
                    # it received and closes the response stream.
                    await asyncio.wait({receiving}, timeout=_GOOGLE_FINAL_RESULTS_TIMEOUT_SECONDS)
            finally:
                closing.cancel()
                if not receiving.done():
                    receiving.cancel()
                    cancel_call = getattr(responses, "cancel", None)
                    if callable(cancel_call):
                        cancel_call()
                await asyncio.gather(closing, receiving, return_exceptions=True)
            if receiving.cancelled():
                logger.warning("Google final results did not arrive before the stream closed")
                return
            receiving.result()

    _GOOGLE_FINALIZING_SERVICE_CLASSES[base] = ScriberGoogleSTTService
    return ScriberGoogleSTTService


SonioxSTTService = None
SonioxContextObject = None


def _format_speaker_transcript_tokens(tokens: list[dict[str, Any]]) -> str:
    """Format provider tokens with contiguous speaker labels."""
    if not tokens:
        return ""

    segments: list[tuple[int, str]] = []
    speaker_numbers: dict[str, int] = {}
    current_speaker: str | None = None
    current_text: list[str] = []

    for token in tokens:
        if not isinstance(token, dict):
            continue
        text = str(token.get("text") or "")
        speaker_value = token.get("speaker")
        speaker = "" if speaker_value in (None, "") else str(speaker_value).strip()

        if speaker and speaker != current_speaker:
            if current_text and current_speaker:
                segments.append((speaker_numbers[current_speaker], "".join(current_text).strip()))
            current_speaker = speaker
            speaker_numbers.setdefault(speaker, len(speaker_numbers) + 1)
            current_text = [text]
        else:
            current_text.append(text)

    if current_text and current_speaker:
        segments.append((speaker_numbers[current_speaker], "".join(current_text).strip()))

    if not segments:
        return "".join(str(t.get("text") or "") for t in tokens if isinstance(t, dict)).strip()

    return "\n\n".join(f"[Speaker {speaker}]: {text}" for speaker, text in segments if text)


def direct_file_workflow_timeout_seconds(
    expected_duration_seconds: float | None,
    *,
    minimum_seconds: float = 600.0,
    maximum_seconds: float = 21_600.0,
) -> float:
    """Bound the outer file workflow while allowing long local inference.

    Provider adapters retain tighter upload and polling budgets. The outer
    owner also covers decoded-PCM routes such as local ONNX, so it allows a
    little more than real time plus fixed setup/finalization overhead, capped at
    six hours to retain deterministic cancellation.
    """
    try:
        duration = float(expected_duration_seconds or 0.0)
    except TypeError, ValueError:
        duration = 0.0
    if not math.isfinite(duration) or duration < 0.0:
        duration = 0.0
    try:
        minimum = max(1.0, float(minimum_seconds))
    except TypeError, ValueError:
        minimum = 600.0
    if not math.isfinite(minimum):
        minimum = 600.0
    try:
        maximum = max(minimum, float(maximum_seconds))
    except TypeError, ValueError:
        maximum = max(minimum, 21_600.0)
    if not math.isfinite(maximum):
        maximum = max(minimum, 21_600.0)
    return min(maximum, max(minimum, 300.0 + duration * 1.1))


def _word_value(word: Any, key: str) -> Any:
    if isinstance(word, dict):
        return word.get(key)
    return getattr(word, key, None)


def _format_deepgram_words_with_speakers(words: list[Any]) -> str:
    speaker_map: dict[str, int] = {}
    next_speaker = 1
    blocks: list[tuple[int, list[str]]] = []

    for word in words:
        speaker_raw = _word_value(word, "speaker")
        if speaker_raw is None or speaker_raw == "":
            continue
        text = str(_word_value(word, "punctuated_word") or _word_value(word, "word") or "").strip()
        if not text:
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

    return "\n\n".join(f"[Speaker {speaker_num}]: {' '.join(parts)}" for speaker_num, parts in blocks if parts).strip()


def _diarized_text_from_frame_result(result: Any) -> str:
    if isinstance(result, list):
        tokens = [token for token in result if isinstance(token, dict)]
        if tokens and any(token.get("speaker") not in (None, "") for token in tokens):
            return _format_speaker_transcript_tokens(tokens)
        return ""

    channel = getattr(result, "channel", None)
    alternatives = getattr(channel, "alternatives", None)
    if alternatives:
        alternative = alternatives[0]
        words = getattr(alternative, "words", None)
        if words:
            formatted = _format_deepgram_words_with_speakers(list(words))
            if formatted:
                return formatted

    if isinstance(result, dict):
        channel_payload = result.get("channel")
        if isinstance(channel_payload, dict):
            alternatives_payload = channel_payload.get("alternatives")
            if isinstance(alternatives_payload, list) and alternatives_payload:
                alternative = alternatives_payload[0]
                if isinstance(alternative, dict):
                    words = alternative.get("words")
                    if isinstance(words, list):
                        return _format_deepgram_words_with_speakers(words)

    return ""


class SonioxAsyncProcessor(FrameProcessor):
    """Async Soniox transcription using REST API; buffers audio and submits on EndFrame."""

    def __init__(
        self,
        api_key: str,
        custom_vocab: str = "",
        model: str = "stt-async-v6",
        session: aiohttp.ClientSession = None,
        on_progress: Callable[[str], None] | None = None,
        enable_speaker_diarization: bool = False,
        base_url: str | None = None,
    ):
        super().__init__()
        self.api_key = api_key
        self.custom_vocab = custom_vocab
        self.model = model
        self.session = session
        self.on_progress = on_progress
        self.enable_speaker_diarization = enable_speaker_diarization
        self.base_url = base_url or soniox_rest_api_base_url(Config.SONIOX_REGION)
        self._buffer = self._create_buffer()
        self._buffer_size = 0
        self._sample_rate = None
        self._channels = None

    def _create_buffer(self):
        """Use spooled temp file to cap RAM usage for long recordings."""
        return create_pcm_spool()

    def _reset_buffer(self) -> None:
        close_pcm_spool(getattr(self, "_buffer", None))
        self._buffer = self._create_buffer()
        self._buffer_size = 0

    def __del__(self) -> None:
        close_pcm_spool(getattr(self, "_buffer", None))

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

        if isinstance(frame, InputAudioRawFrame):
            if not self._sample_rate:
                self._sample_rate = frame.sample_rate
            if not self._channels:
                self._channels = frame.num_channels
            self._buffer_size = await append_pcm_frame(
                self._buffer,
                self._buffer_size,
                frame.audio,
            )
            await self.push_frame(frame, direction)
        elif isinstance(frame, (EndFrame, StopFrame, CancelFrame)):
            try:
                if isinstance(frame, CancelFrame):
                    logger.debug("Soniox async: discarding canceled recording")
                elif getattr(self, "_skip_terminal_transcription", False):
                    logger.info("Soniox async: skipping terminal transcription for silent recording")
                elif not self._buffer_size:
                    logger.debug("Soniox async: no audio buffered; skipping transcription")
                else:
                    self._buffer.seek(0)
                    text = await self._transcribe_async(
                        audio_stream=self._buffer,
                        audio_size=self._buffer_size,
                    )
                    await self.push_frame(
                        TranscriptionFrame(
                            text=text,
                            user_id="user",
                            timestamp=time_now_iso8601(),
                            result=None,
                        ),
                        direction,
                    )
            except Exception as e:
                logger.error("Soniox async transcription failed (error_type={})", type(e).__name__)
                await self.push_frame(
                    ErrorFrame(error=f"soniox async error: {provider_user_error('soniox', e).message}"), direction
                )
            finally:
                self._reset_buffer()
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)

    def _report_progress(self, msg: str) -> None:
        """Report progress to callback if set."""
        if self.on_progress:
            try:
                self.on_progress(msg)
            except Exception as exc:
                logger.debug("Soniox progress callback failed: {}", type(exc).__name__)

    async def _transcribe_async(
        self,
        audio_bytes: bytes | None = None,
        *,
        audio_stream: BinaryIO | None = None,
        audio_size: int | None = None,
    ) -> str:
        """
        Upload audio to Soniox async API as WebM/Opus, with a local WAV encoding fallback.
        """
        raw_audio_size = len(audio_bytes) if audio_bytes is not None else int(audio_size or 0)
        if raw_audio_size <= 0:
            return ""
        headers = {"Authorization": f"Bearer {self.api_key}"}
        done_statuses = {"completed", "done", "succeeded", "success"}
        error_statuses = {"error", "failed", "canceled", "cancelled"}
        poll_start = asyncio.get_running_loop().time()
        # Heuristic: allow at least 60s, or up to ~3x audio duration (min 2m, max 10m)
        sr = self._sample_rate or 16000
        ch = self._channels or 1
        audio_secs = raw_audio_size / max(1, (sr * ch * 2))
        poll_timeout = min(600.0, max(120.0, max(60.0, audio_secs * 3.0)))

        self._report_progress("Uploading audio...")

        cleanup_paths: tuple[str, ...] = ()
        encoded_stream: BinaryIO | None = None
        if audio_stream is not None:
            encoded_stream, content_type, filename, cleanup_paths = await self._encode_audio_stream(
                audio_stream,
                prefer_webm=True,
            )
            file_content: bytes | BinaryIO = encoded_stream
            encoded_size = self._stream_size(encoded_stream)
        else:
            file_content, content_type, filename = await self._encode_audio(
                audio_bytes or b"",
                prefer_webm=True,
            )
            encoded_size = len(file_content)
        if Config.DEBUG:
            logger.info(f"Soniox async upload using {filename} ({encoded_size} bytes)")

        async def upload_file(
            content: bytes | BinaryIO,
            *,
            upload_content_type: str,
            upload_filename: str,
        ) -> str:
            data = aiohttp.FormData()
            data.add_field(
                "file",
                content,
                filename=upload_filename,
                content_type=upload_content_type,
            )
            async with self.session.post(
                f"{self.base_url}/files",
                data=data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=120),
            ) as response:
                if response.status in (200, 201):
                    payload = await _pl().read_response_json_limited(response, 64 * 1024 * 1024)
                    uploaded_file_id = str(payload.get("id") or "").strip()
                    if not uploaded_file_id:
                        raise RuntimeError("Soniox file upload response did not include an id")
                    return uploaded_file_id

                await _raise_soniox_status(response, "upload")
                raise provider_transport_error("soniox", "upload", status=response.status, code="unexpected_status")

        file_id: str | None = None
        transcription_id: str | None = None
        try:
            file_id = await upload_file(
                file_content,
                upload_content_type=content_type,
                upload_filename=filename,
            )
            if not file_id:
                raise RuntimeError("Soniox file upload completed without a file id")

            payload = {"file_id": file_id, "model": self.model}
            # Build proper context object if custom_vocab is provided
            if self.custom_vocab:
                terms = [t.strip() for t in self.custom_vocab.split(",") if t.strip()]
                if terms:
                    payload["context"] = {"terms": terms}
            # Enable speaker diarization for file/youtube transcription
            if self.enable_speaker_diarization:
                payload["enable_speaker_diarization"] = True

            async with self.session.post(
                f"{self.base_url}/transcriptions",
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as resp2:
                await _raise_soniox_status(resp2, "transcription_create")
                transcription_id = (await _pl().read_response_json_limited(resp2, 64 * 1024 * 1024))["id"]

                # Poll status with exponential backoff
                self._report_progress("Processing transcription...")
                poll_count = 0
                delay = 0.5  # Start with 500ms for quick jobs
                poll_start_time = asyncio.get_running_loop().time()

                while True:
                    elapsed = asyncio.get_running_loop().time() - poll_start
                    if elapsed > poll_timeout:
                        raise TimeoutError("Soniox async transcription polling timed out")

                    async with self.session.get(
                        f"{self.base_url}/transcriptions/{transcription_id}",
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as r:
                        await _raise_soniox_status(r, "transcription_poll")
                        status_payload = await _pl().read_response_json_limited(r, 64 * 1024 * 1024)
                        status = (status_payload.get("status") or "").lower()
                        if status in done_statuses:
                            break
                        if status in error_statuses:
                            raise provider_transport_error(
                                "soniox",
                                "transcription",
                                code="provider_error",
                                response_body=str(status_payload.get("error_message", ""))[: 64 * 1024],
                            )

                    poll_count += 1

                    # OPTIMIZED: Exponential backoff polling with adaptive delays
                    # Fast polling for short audio (0.5s), slower for long audio (up to 5s)
                    # Reduces API calls by ~80% for long audio (600 polls → 120 polls)
                    if poll_start_time is None:
                        poll_start_time = asyncio.get_running_loop().time()

                    elapsed = asyncio.get_running_loop().time() - poll_start

                    if elapsed < 10:
                        # Fast polling for quick jobs (0-10s)
                        delay = 0.5
                    elif elapsed < 30:
                        # Medium polling for short-medium jobs (10-30s)
                        delay = 1.0
                    elif elapsed < 120:
                        # Longer audio, moderate polling (30-120s)
                        delay = 2.0
                    else:
                        # Very long audio, slow down polling (120s+)
                        delay = 5.0

                    # Log periodically for debugging
                    if poll_count % 10 == 0:
                        elapsed = int(asyncio.get_running_loop().time() - poll_start)
                        logger.debug(f"Soniox async polling: {elapsed}s elapsed, delay={delay}s")

                    await asyncio.sleep(delay)

            self._report_progress("Retrieving transcript...")
            async with self.session.get(
                f"{self.base_url}/transcriptions/{transcription_id}/transcript",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=60),
            ) as r3:
                await _raise_soniox_status(r3, "transcript_fetch")
                transcript_payload = await _pl().read_response_json_limited(r3, 64 * 1024 * 1024)
                tokens = transcript_payload.get("tokens")
                token_list = tokens if isinstance(tokens, list) else []
                text = ""
                if self.enable_speaker_diarization and token_list:
                    text = _format_speaker_transcript_tokens([token for token in token_list if isinstance(token, dict)])
                if not text:
                    text = transcript_payload.get("text", "")
                if text:
                    logger.info(f"Soniox async transcription completed ({len(text)} chars)")
                self._report_progress("Completed")

                return text

        except Exception as e:
            logger.error("Soniox async transcription failed (error_type={})", type(e).__name__)
            raise
        finally:
            # Cancellation is a BaseException on current Python versions, so
            # remote cleanup must live in finally rather than except Exception.
            if file_id:
                await self._cleanup_soniox_resources(
                    file_id,
                    transcription_id,
                    headers,
                )
            if encoded_stream is not None:
                try:
                    encoded_stream.close()
                except Exception as exc:
                    logger.debug("Soniox encoded-stream cleanup failed: {}", type(exc).__name__)
            for cleanup_path in cleanup_paths:
                try:
                    os.unlink(cleanup_path)
                except FileNotFoundError:
                    pass
                except Exception as exc:
                    logger.debug("Soniox temporary audio cleanup failed (error_type={})", type(exc).__name__)

    @staticmethod
    def _stream_size(stream: BinaryIO) -> int:
        current = stream.tell()
        stream.seek(0, os.SEEK_END)
        size = stream.tell()
        stream.seek(current)
        return max(0, int(size))

    async def _encode_audio_stream(
        self,
        audio_stream: BinaryIO,
        *,
        prefer_webm: bool = True,
    ) -> tuple[BinaryIO, str, str, tuple[str, ...]]:
        """Encode spooled PCM without materializing the recording as one bytes object."""
        sr = self._sample_rate or 16000
        ch = self._channels or 1
        ffmpeg = _pl().find_media_tool("ffmpeg") if prefer_webm else None
        if ffmpeg:
            with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as output:
                output_path = output.name
            proc = None
            feed_task: asyncio.Task | None = None
            try:
                cmd = [
                    ffmpeg,
                    "-y",
                    "-f",
                    "s16le",
                    "-ar",
                    str(sr),
                    "-ac",
                    str(ch),
                    "-i",
                    "pipe:0",
                    "-c:a",
                    "libopus",
                    "-ar",
                    "48000",
                    "-ac",
                    "1",
                    "-b:a",
                    "32k",
                    "-application",
                    "voip",
                    output_path,
                ]
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **hidden_subprocess_kwargs(),
                )

                async def _feed_pcm() -> None:
                    assert proc is not None and proc.stdin is not None
                    audio_stream.seek(0)
                    try:
                        while chunk := audio_stream.read(1024 * 1024):
                            proc.stdin.write(chunk)
                            await proc.stdin.drain()
                    finally:
                        proc.stdin.close()

                feed_task = asyncio.create_task(_feed_pcm(), name="soniox_ffmpeg_pcm_feed")
                _stdout, stderr = await _pl().communicate_or_kill_on_cancel(
                    proc,
                    max_stdout_bytes=64 * 1024,
                    max_stderr_bytes=1024 * 1024,
                )
                await feed_task
                if proc.returncode != 0:
                    raise RuntimeError(f"FFmpeg encoding failed: {stderr.decode('utf-8', errors='replace')}")
                # The caller owns this stream and closes it after the provider request.
                encoded = open(output_path, "rb")  # noqa: SIM115
                return encoded, "audio/webm", "audio.webm", (output_path,)
            except asyncio.CancelledError:
                if feed_task is not None and not feed_task.done():
                    feed_task.cancel()
                    await asyncio.gather(feed_task, return_exceptions=True)
                with contextlib.suppress(OSError):
                    os.unlink(output_path)
                raise
            except Exception as exc:
                if feed_task is not None and not feed_task.done():
                    feed_task.cancel()
                    await asyncio.gather(feed_task, return_exceptions=True)
                with contextlib.suppress(OSError):
                    os.unlink(output_path)
                logger.warning(f"WebM stream encode failed ({exc}); falling back to WAV")

        wav_stream = await asyncio.to_thread(pcm_stream_to_wav, audio_stream, sr, ch)
        return wav_stream, "audio/wav", "audio.wav", ()

    async def _encode_audio(self, audio_bytes: bytes, prefer_webm: bool = True):
        """
        Encode raw PCM to WebM/Opus (preferred) or WAV.

        Uses temporary file for WebM encoding because WebM containers require
        seekable output to write duration metadata in the header. Piping to
        stdout produces files with missing/zero duration that Soniox rejects
        with 400 Bad Request.
        """

        sr = self._sample_rate or 16000
        ch = self._channels or 1

        # Calculate audio duration from PCM data (16-bit = 2 bytes per sample)
        bytes_per_sample = 2 * ch  # int16 * channels
        num_samples = len(audio_bytes) // bytes_per_sample
        duration_secs = num_samples / sr

        ffmpeg = _pl().find_media_tool("ffmpeg") if prefer_webm else None
        if ffmpeg:
            # Use temporary files for WebM - required for proper duration metadata
            # WebM/Matroska containers need seekable output to write duration to header
            tmp_input_path = None
            tmp_output_path = None
            proc = None
            try:
                # Write PCM to temp input file
                with tempfile.NamedTemporaryFile(suffix=".pcm", delete=False) as tmp_input:
                    tmp_input.write(audio_bytes)
                    tmp_input_path = tmp_input.name

                # Create temp output file path
                tmp_output_path = tmp_input_path.replace(".pcm", ".webm")

                # Two-pass encoding: input file → output file (allows FFmpeg to write duration)
                cmd = [
                    ffmpeg,
                    "-y",  # Overwrite output
                    "-f",
                    "s16le",  # Input format: signed 16-bit little-endian PCM
                    "-ar",
                    str(sr),  # Input sample rate
                    "-ac",
                    str(ch),  # Input channels
                    "-i",
                    tmp_input_path,  # Read from temp file
                    "-c:a",
                    "libopus",  # Encode to Opus
                    "-ar",
                    "48000",  # Output sample rate (Opus standard)
                    "-ac",
                    "1",  # Mono output
                    "-b:a",
                    "32k",  # Bitrate
                    "-application",
                    "voip",  # Optimize for voice
                    tmp_output_path,  # Write to temp file (allows seeking for duration)
                ]

                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **hidden_subprocess_kwargs(),
                )

                # FFmpeg's stderr and OS errors name temporary paths under the
                # user's profile; only the exit status and error type are logged.
                await _pl().communicate_or_kill_on_cancel(
                    proc,
                    max_stdout_bytes=64 * 1024,
                    max_stderr_bytes=1024 * 1024,
                )

                if proc.returncode != 0:
                    raise RuntimeError(f"FFmpeg encoding failed (exit code {proc.returncode})")

                # Read the WebM file with proper duration metadata
                with open(tmp_output_path, "rb") as f:
                    webm_bytes = f.read()

                if Config.DEBUG:
                    logger.info(f"Encoded PCM to WebM via temp file ({len(webm_bytes)} bytes, {duration_secs:.2f}s)")

                return webm_bytes, "audio/webm", "audio.webm"

            except Exception as e:
                logger.warning(
                    "WebM encode failed ({}{}); falling back to WAV",
                    type(e).__name__,
                    f", exit code {proc.returncode}" if proc is not None and proc.returncode else "",
                )
            finally:
                # Clean up temp files
                try:
                    if tmp_input_path and os.path.exists(tmp_input_path):
                        os.unlink(tmp_input_path)
                    if tmp_output_path and os.path.exists(tmp_output_path):
                        os.unlink(tmp_output_path)
                except Exception:
                    pass

        # WAV fallback (already in-memory)
        buf = io.BytesIO()
        with contextlib.closing(wave.open(buf, "wb")) as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)  # int16
            wf.setframerate(sr)
            wf.writeframes(audio_bytes)
        return buf.getvalue(), "audio/wav", "audio.wav"

    async def _cleanup_soniox_resources(self, file_id: str, transcription_id: str | None, headers: dict):
        """Delete file and transcription from Soniox to avoid hitting file limits."""
        # Delete transcription first (it references the file)
        if transcription_id:
            try:
                async with self.session.delete(
                    f"{self.base_url}/transcriptions/{transcription_id}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status in (200, 204, 404):
                        logger.debug("Deleted Soniox transcription")
                    else:
                        logger.warning("Failed to delete Soniox transcription (status={})", resp.status)
            except Exception as e:
                logger.warning("Soniox transcription cleanup failed (error_type={})", type(e).__name__)

        # Delete the uploaded file
        if file_id:
            try:
                async with self.session.delete(
                    f"{self.base_url}/files/{file_id}",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status in (200, 204, 404):
                        logger.debug("Deleted Soniox file")
                    else:
                        logger.warning("Failed to delete Soniox file (status={})", resp.status)
            except Exception as e:
                logger.warning("Soniox file cleanup failed (error_type={})", type(e).__name__)


def _pipecat_language(language: str | None) -> Language | str | None:
    normalized = str(language or "").strip().lower().replace("_", "-")
    if not normalized or normalized == "auto":
        return None
    lang = LANGUAGE_MAP.get(normalized) or LANGUAGE_MAP.get(normalized.split("-", 1)[0])
    return lang if lang else None


def _filter_supported_kwargs(callable_obj: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        signature = inspect.signature(callable_obj)
    except TypeError, ValueError:
        return dict(kwargs)
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values()):
        return dict(kwargs)
    return {key: value for key, value in kwargs.items() if key in signature.parameters}


def _mistral_segmented_live_model() -> str:
    model = (Config.MISTRAL_RT_MODEL or "").strip()
    if "realtime" in model.lower():
        fallback = (Config.MISTRAL_ASYNC_MODEL or Config.DEFAULT_MISTRAL_ASYNC_MODEL).strip()
        logger.info(
            "Mistral segmented live path cannot use realtime-only model '{}'; using '{}' instead",
            model,
            fallback,
        )
        return fallback
    return model or (Config.MISTRAL_ASYNC_MODEL or Config.DEFAULT_MISTRAL_ASYNC_MODEL)


def _is_assemblyai_37_streaming_model(model: object) -> bool:
    return isinstance(model, str) and model.strip().lower().startswith("assemblyai-stt-3-7")


_ASSEMBLYAI_37_COMPAT_SERVICE_CLASSES: dict[type, type] = {}


def _assemblyai_37_compatible_service_class(base: type) -> type:
    """Adapt Pipecat 1.14's AssemblyAISTTService for AssemblyAI-STT-3.7 streaming.

    Pipecat 1.14 gates U3-Pro turn detection and ``language_codes`` on a fixed
    prefix tuple that predates ``assemblyai-stt-3-7-realtime(-agent)``.
    Without this shim, Pipecat would emit legacy ``end_of_turn_confidence_threshold``
    and omit ``language_codes`` on 3.7 WebSocket handshakes.
    """
    if not (hasattr(base, "_configure_pipecat_turn_mode") and hasattr(base, "_build_ws_url")):
        return base
    cached = _ASSEMBLYAI_37_COMPAT_SERVICE_CLASSES.get(base)
    if cached is not None:
        return cached

    import json
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    class ScriberAssemblyAISTTService(base):
        def _configure_pipecat_turn_mode(self, settings, is_u3_pro: bool):
            effective_u3_pro = bool(is_u3_pro or _is_assemblyai_37_streaming_model(getattr(settings, "model", None)))
            return super()._configure_pipecat_turn_mode(settings, effective_u3_pro)

        def _build_ws_url(self) -> str:
            ws_url = super()._build_ws_url()
            model_name = getattr(getattr(self, "_settings", None), "model", None)
            if not _is_assemblyai_37_streaming_model(model_name):
                return ws_url
            parts = urlsplit(ws_url)
            query = parse_qsl(parts.query, keep_blank_values=True)
            has_language_codes = any(key == "language_codes" for key, _ in query)
            rewritten: list[tuple[str, str]] = []
            for key, value in query:
                if key == "language_code" and value and not has_language_codes:
                    rewritten.append(("language_codes", json.dumps([value])))
                    has_language_codes = True
                elif key == "end_of_turn_confidence_threshold":
                    continue
                else:
                    rewritten.append((key, value))
            return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(rewritten), parts.fragment))

    _ASSEMBLYAI_37_COMPAT_SERVICE_CLASSES[base] = ScriberAssemblyAISTTService
    return ScriberAssemblyAISTTService


def _create_assemblyai_realtime_service(
    *,
    api_key: str,
    model: str,
    language: str,
    custom_vocab: str,
) -> object:
    from src.assemblyai_async_stt import (
        assemblyai_universal_35_language_code,
        build_keyterms_from_vocab,
    )

    module = _pl().import_provider_runtime_module("assemblyai_realtime", "pipecat.services.assemblyai.stt")
    service_cls = getattr(module, "AssemblyAISTTService", None)
    if service_cls is None:
        raise RuntimeError("AssemblyAI Pipecat STT service is unavailable in this build.")

    settings_cls = getattr(service_cls, "Settings", None)
    language_code = assemblyai_universal_35_language_code(language)
    keyterms = build_keyterms_from_vocab(custom_vocab)

    if settings_cls is None:
        raise RuntimeError("AssemblyAI realtime transcription requires Pipecat 1.14.0.")

    settings_candidates = {"model": model}
    if language_code:
        settings_candidates["language_code"] = language_code
    if keyterms:
        settings_candidates["keyterms_prompt"] = keyterms[:100]
    settings_candidates["speaker_labels"] = False
    settings_kwargs = _filter_supported_kwargs(settings_cls, settings_candidates)
    if settings_kwargs.get("model") != model:
        raise RuntimeError("AssemblyAI Pipecat settings cannot bind the frozen model.")
    if keyterms and settings_kwargs.get("keyterms_prompt") != keyterms[:100]:
        raise RuntimeError("AssemblyAI Pipecat settings cannot bind the frozen vocabulary.")
    settings = settings_cls(**settings_kwargs)
    service_candidates = {
        "api_key": api_key,
        "sample_rate": Config.SAMPLE_RATE,
        "settings": settings,
        "vad_force_turn_endpoint": True,
    }
    if language_code and "language_code" not in settings_kwargs:
        service_candidates["language"] = _pipecat_language(language)
    service_kwargs = _filter_supported_kwargs(service_cls, service_candidates)
    if (
        language_code
        and "language_code" not in settings_kwargs
        and service_kwargs.get("language") != _pipecat_language(language)
    ):
        raise RuntimeError("AssemblyAI Pipecat service cannot bind the frozen language.")
    effective_cls = _assemblyai_37_compatible_service_class(service_cls)
    return effective_cls(**service_kwargs)


def _load_soniox_realtime_classes():
    global SonioxSTTService, SonioxContextObject
    if SonioxSTTService:
        return SonioxSTTService, SonioxContextObject
    module = _pl().import_provider_runtime_module("soniox", "pipecat.services.soniox.stt")
    from src.soniox_realtime import SonioxSTTService as AuthenticatedSonioxSTTService

    SonioxSTTService = AuthenticatedSonioxSTTService
    SonioxContextObject = getattr(module, "SonioxContextObject", None)
    return SonioxSTTService, SonioxContextObject


class ConnectionErrorHandlerProcessor(FrameProcessor):
    """Record provider errors and clean up capture for connection/fatal failures."""

    def __init__(
        self,
        on_error: Callable[[str], None] | None = None,
        cleanup_callback: Callable[[], None] | None = None,
        on_provider_error: Callable[[str], None] | None = None,
    ):
        super().__init__()
        self.on_error = on_error
        self.cleanup_callback = cleanup_callback
        self.on_provider_error = on_provider_error
        self._error_triggered = False

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

        # Catch STT ErrorFrames. All provider errors are terminal for the active
        # live recording; connection failures additionally stop capture early.
        if isinstance(frame, ErrorFrame):
            error_msg = str(frame.error) if hasattr(frame, "error") else str(frame)
            error_lower = error_msg.lower()

            # Legacy services communicate connection failure through text;
            # dedicated adapters can use Pipecat's structured fatal marker.
            is_connection_error = (
                "timeout" in error_lower
                or "handshake" in error_lower
                or "connection" in error_lower
                or "cannot connect" in error_lower
                or "could not connect" in error_lower
                or "clientconnectorerror" in error_lower
                or "websocket" in error_lower
            )

            requires_capture_cleanup = is_connection_error or bool(getattr(frame, "fatal", False))

            if requires_capture_cleanup:
                # A failed socket can yield more than one ErrorFrame (for
                # example, a send failure followed by a receive-loop close).
                # Consume every duplicate so downstream processors see neither
                # an error flood nor frames after terminal cleanup began.
                if self._error_triggered:
                    return
                self._error_triggered = True

                if self.on_provider_error:
                    try:
                        self.on_provider_error(error_msg)
                    except Exception as e:
                        logger.warning(f"Provider error callback failed: {e}")

                logger.error("Terminal provider error detected")

                # Trigger error callback
                if self.on_error:
                    try:
                        self.on_error(error_msg)
                    except Exception as e:
                        logger.warning(f"Error callback failed: {e}")

                # Trigger cleanup (stops microphone to prevent frame flood)
                if self.cleanup_callback:
                    try:
                        self.cleanup_callback()
                    except Exception as e:
                        logger.warning(f"Cleanup callback failed: {e}")

                # Don't propagate connection errors downstream
                return

            if not self._error_triggered and self.on_provider_error:
                try:
                    self.on_provider_error(error_msg)
                except Exception as e:
                    logger.warning(f"Provider error callback failed: {e}")

        await self.push_frame(frame, direction)


class _FileProviderErrorProcessor(FrameProcessor):
    """Route downstream provider errors to the worker that owns file cleanup."""

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if isinstance(frame, ErrorFrame):
            # The worker only receives errors upstream. Reuse its error handler
            # so failures cancel unfinished input too, without a detached task
            # or waiting for teardown from inside the provider's processing lane.
            await self.push_frame(frame, FrameDirection.UPSTREAM)
            return
        await self.push_frame(frame, direction)


class PipecatVadSpeechObserver(FrameProcessor):
    """Tracks Pipecat VAD speech events for diagnostics and silent-session skips."""

    def __init__(self, *, enabled: bool):
        super().__init__()
        self.enabled = bool(enabled)
        self._started_count = 0
        self._stopped_count = 0
        self._audio_frame_count = 0
        self._speaking = False
        self._speech_observed = False
        self._last_started_at = 0.0
        self._last_stopped_at = 0.0

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

        # Pipecat broadcasts turn frames in both directions. Count only the
        # canonical downstream VAD path so a downstream UserTurnProcessor's
        # generic frames cannot double the diagnostics on their upstream leg.
        if self.enabled and direction == FrameDirection.DOWNSTREAM:
            now = time.monotonic()
            if isinstance(frame, InputAudioRawFrame):
                self._audio_frame_count += 1
            elif isinstance(frame, (VADUserStartedSpeakingFrame, UserStartedSpeakingFrame)):
                self._started_count += 1
                self._speaking = True
                self._speech_observed = True
                self._last_started_at = now
            elif isinstance(frame, (VADUserStoppedSpeakingFrame, UserStoppedSpeakingFrame)):
                self._stopped_count += 1
                self._speaking = False
                self._last_stopped_at = now

        await self.push_frame(frame, direction)

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "enabled": self.enabled,
            "speechObserved": bool(self._speech_observed),
            "speaking": bool(self._speaking),
            "audioFrameCount": int(self._audio_frame_count),
            "speechStartedCount": int(self._started_count),
            "speechStoppedCount": int(self._stopped_count),
            "lastSpeechStartedAgoSeconds": (
                round(now - self._last_started_at, 3) if self._last_started_at > 0 else None
            ),
            "lastSpeechStoppedAgoSeconds": (
                round(now - self._last_stopped_at, 3) if self._last_stopped_at > 0 else None
            ),
        }


class SegmentedSTTRecordingGate(FrameProcessor):
    """Supplies recording boundaries without requiring a local VAD analyzer.

    Segmented upload services use the frames to decide when to submit buffered
    audio; several native streaming services use the stop frame as an explicit
    final commit. By default Scriber keeps one recording-wide turn. On eligible
    segmented routes an attached Silero processor may instead provide multiple
    boundaries at pauses.
    """

    def __init__(
        self,
        *,
        vad_segmentation_enabled: bool,
        stop_strategy: str = LIVE_STT_STOP_END_FRAME_FINALIZES,
    ):
        super().__init__()
        self.vad_segmentation_enabled = bool(vad_segmentation_enabled)
        self.stop_strategy = str(stop_strategy or LIVE_STT_STOP_END_FRAME_FINALIZES)
        self._whole_recording_open = False
        self._whole_recording_closed = False
        self._vad_user_speaking = False

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, StartFrame):
            self._whole_recording_open = False
            self._whole_recording_closed = False
            self._vad_user_speaking = False
            await self.push_frame(frame, direction)
            if not self.vad_segmentation_enabled:
                self._whole_recording_open = True
                logger.debug("Opening recording-wide STT upload boundary (local VAD segmentation disabled)")
                await self.push_frame(VADUserStartedSpeakingFrame(), direction)
            return

        if isinstance(frame, CancelFrame):
            # A synthetic VAD stop commits buffered audio at the provider.
            # Abandon the boundary so cancellation and cleanup cannot upload it.
            self._whole_recording_open = False
            self._whole_recording_closed = True
            self._vad_user_speaking = False
            await self.push_frame(frame, direction)
            return

        if self.vad_segmentation_enabled:
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self._vad_user_speaking = True
            elif isinstance(frame, VADUserStoppedSpeakingFrame):
                self._vad_user_speaking = False
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, (VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame)):
            # VAD is still used upstream for silence detection, but it must not
            # split HTTP upload-based STT providers unless the user opted in.
            return

        if isinstance(frame, (EndFrame, StopFrame)):
            await self.flush_segment(direction=direction)
            await self.push_frame(frame, direction)
            return

        await self.push_frame(frame, direction)

    async def flush_segment(self, *, direction=FrameDirection.DOWNSTREAM) -> bool:
        if self.vad_segmentation_enabled:
            if not self._vad_user_speaking:
                return False
            self._vad_user_speaking = False
            logger.debug("Flushing active VAD segment for segmented STT service")
            await self.push_frame(VADUserStoppedSpeakingFrame(), direction)
            return True

        if self._whole_recording_closed:
            return False
        if not self._whole_recording_open:
            self._whole_recording_open = True
            await self.push_frame(VADUserStartedSpeakingFrame(), direction)
        self._whole_recording_closed = True
        logger.debug("Closing recording-wide STT upload boundary")
        await self.push_frame(VADUserStoppedSpeakingFrame(), direction)
        return True


class _ProviderIngressDrainFrame(SystemFrame):
    """Private same-lane fence for terminal buffered provider ingress."""

    def __init__(self) -> None:
        super().__init__()
        self._acknowledged = asyncio.Event()

    def acknowledge(self) -> None:
        self._acknowledged.set()

    async def wait(self) -> None:
        await self._acknowledged.wait()


class _ProviderIngressDrainProcessor(FrameProcessor):
    """Acknowledge the private drain fence immediately after the STT step."""

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM and isinstance(frame, _ProviderIngressDrainFrame):
            frame.acknowledge()
            return
        await self.push_frame(frame, direction)


class _ProviderCommitResults:
    """Counts the results a realtime service returned for committed audio."""

    def __init__(self) -> None:
        self.settled = 0
        self._changed = asyncio.Event()

    def settle(self) -> None:
        self.settled += 1
        self._changed.set()

    async def wait_for(self, expected: int, *, idle_timeout: float) -> bool:
        """Wait for ``expected`` results while each one arrives within the timeout."""
        while self.settled < expected:
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=idle_timeout)
            except TimeoutError:
                return False
        return True


def _provider_commit_results(service: Any) -> _ProviderCommitResults:
    results = getattr(service, "_scriber_provider_commit_results", None)
    if results is None:
        results = _ProviderCommitResults()
        service._scriber_provider_commit_results = results
    return results


def _pcm16_rms(audio: bytes) -> float:
    samples = np.frombuffer(audio[: len(audio) - len(audio) % 2], dtype="<i2")
    if not samples.size:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))


class _FileCommitFlushFrame(SystemFrame):
    """Private same-lane fence that closes a file's last commit segment."""

    def __init__(self) -> None:
        super().__init__()
        self._acknowledged = asyncio.Event()

    def acknowledge(self) -> None:
        self._acknowledged.set()

    @property
    def acknowledged(self) -> bool:
        return self._acknowledged.is_set()

    async def wait(self) -> None:
        await self._acknowledged.wait()


class _FileCommitSegmenter(FrameProcessor):
    """Close segments for services that transcribe only on a VAD stop.

    The file pipeline has no local VAD, so OpenAI and segmented uploads such as
    Groq never transcribed a file, ElevenLabs only what it committed on its
    own, and Deepgram lost the results EndFrame cut off. With ``periodic`` a
    segment closes at the first pause after the minimum length, or at the
    maximum; the flush fence closes the last segment behind every audio frame.
    """

    def __init__(self, *, periodic: bool):
        super().__init__()
        self._periodic = periodic
        self.commits = 0
        self._sample_rate = 0
        self._channels = 1
        self._segment_samples = 0
        self._segment_peak = 0.0
        self._quiet_samples = 0

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, _FileCommitFlushFrame):
            if self._sample_rate and self._segment_samples:
                # A forced periodic cut may leave only the end of a word. Keep
                # that audio and pad it to the provider's minimum commit size
                # instead of silently discarding a short final segment.
                padding_samples = 0
                if self._periodic:
                    padding_samples = max(
                        0, math.ceil(_FILE_COMMIT_MIN_TAIL_SECONDS * self._sample_rate) - self._segment_samples
                    )
                if padding_samples:
                    await self.push_frame(
                        InputAudioRawFrame(
                            audio=b"\x00\x00" * padding_samples * self._channels,
                            sample_rate=self._sample_rate,
                            num_channels=self._channels,
                        ),
                        direction,
                    )
                await self._close_segment(direction)
            frame.acknowledge()
            return

        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            await self.push_frame(VADUserStartedSpeakingFrame(), direction)
        elif isinstance(frame, InputAudioRawFrame) and frame.audio and self._segment_ends_after(frame):
            await self._close_segment(direction)
            await self.push_frame(VADUserStartedSpeakingFrame(), direction)

    def _segment_ends_after(self, frame: InputAudioRawFrame) -> bool:
        self._channels = max(1, int(frame.num_channels or 1))
        samples = len(frame.audio) // (2 * self._channels)
        self._sample_rate = int(frame.sample_rate or self._sample_rate or Config.SAMPLE_RATE)
        self._segment_samples += samples
        if not self._periodic:
            return False
        level = _pcm16_rms(frame.audio)
        self._segment_peak = max(self._segment_peak, level)
        if level <= max(_FILE_COMMIT_SILENCE_RMS, self._segment_peak * _FILE_COMMIT_PAUSE_RATIO):
            self._quiet_samples += samples
        else:
            self._quiet_samples = 0
        seconds = self._segment_samples / self._sample_rate
        if seconds >= _FILE_COMMIT_MAX_SEGMENT_SECONDS:
            return True
        return (
            seconds >= _FILE_COMMIT_MIN_SEGMENT_SECONDS
            and self._quiet_samples >= _FILE_COMMIT_PAUSE_SECONDS * self._sample_rate
        )

    async def _close_segment(self, direction: FrameDirection) -> None:
        await self.push_frame(VADUserStoppedSpeakingFrame(), direction)
        self.commits += 1
        self._segment_samples = 0
        self._segment_peak = 0.0
        self._quiet_samples = 0


class TranscriptionCallbackProcessor(FrameProcessor):
    """Emits interim/final transcription updates via a lightweight callback."""

    def __init__(
        self,
        on_transcription: Callable[[str, bool], None] | None,
        *,
        enable_speaker_diarization: bool = False,
        on_final_transcription: Callable[[], None] | None = None,
    ):
        super().__init__()
        self.on_transcription = on_transcription
        self.enable_speaker_diarization = bool(enable_speaker_diarization)
        self.on_final_transcription = on_final_transcription

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)

        cb = self.on_transcription
        try:
            if isinstance(frame, InterimTranscriptionFrame):
                if frame.text and cb:
                    cb(frame.text, False)
            elif isinstance(frame, TranscriptionFrame):
                if self.enable_speaker_diarization:
                    text = _diarized_text_from_frame_result(frame.result) or frame.text
                else:
                    text = frame.text
                if text:
                    if self.on_final_transcription:
                        self.on_final_transcription()
                    if cb:
                        cb(text, True)
        except Exception as e:
            logger.error(f"TranscriptionCallback error: {e}")

        await self.push_frame(frame, direction)
