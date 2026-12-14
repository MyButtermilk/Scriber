"""Azure MAI Transcribe helpers and buffered processor."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import os
import tempfile
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urlparse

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
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.ai_service import AIService
from pipecat.services.settings import STTSettings
from pipecat.services.stt_latency import DEFAULT_TTFS_P99
from pipecat.services.stt_service import STTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from src.audio_prepare import PreparedProviderAudio
from src.config import Config
from src.core.media_progress import PartProgressCallback
from src.core.provider_audio_formats import (
    AZURE_MAI_MAX_AUDIO_BYTES,
    AZURE_MAI_MAX_AUDIO_DURATION_MS,
    AZURE_MAI_STRUCTURED_MODELS,
)
from src.core.provider_errors import ProviderTransportError, provider_transport_error, provider_user_error
from src.provider_transcript import AZURE_MAI_DIARIZATION_FALLBACK_KEY
from src.runtime.audio_spool import append_pcm_frame, close_pcm_spool, create_pcm_spool
from src.runtime.capture_time_encoder import (
    CaptureTimeEncoderError,
    CaptureTimeFfmpegEncoder,
)
from src.runtime.ffmpeg_commands import classify_ffmpeg_stderr, mp3_encode_pcm_pipe_args, mp3_transcode_args
from src.runtime.http_response import read_response_text_limited
from src.runtime.media_tools import require_media_tool
from src.runtime.provider_progress import report_progress
from src.runtime.subprocess_utils import (
    communicate_or_kill_on_cancel,
    hidden_subprocess_kwargs,
    read_stream_limited,
)

_AZURE_MAI_API_VERSION = "2025-10-15"
_AZURE_MAI_DEFAULT_REGION = "northeurope"
_AZURE_MAI_LEGACY_REGIONS = {"eastus", "northeurope", "southeastasia", "westus"}
_AZURE_MAI_SUPPORTED_REGIONS = _AZURE_MAI_LEGACY_REGIONS | {
    "centralindia",
    "centralus",
    "swedencentral",
    "westeurope",
    "westus2",
}
_AZURE_MAI_PHRASE_LIST_MODELS = AZURE_MAI_STRUCTURED_MODELS | {"mai-transcribe-1.5"}
_AZURE_MAI_DIRECT_UPLOAD_EXTENSIONS = {".mp3"}
_AZURE_MAI_CONTENT_TYPES = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
}
_AZURE_MAI_PRE_CONNECT_RETRY_DELAYS = (0.25, 0.75)
_LIVE_MP3_INLINE_LIMIT = 2 * 1024 * 1024

AzureMaiRawTransport = Callable[..., Awaitable[tuple[int, str]]]


class _NonClosingBinaryReader(io.RawIOBase):
    """Borrow a seekable binary stream without letting aiohttp close it on retry."""

    def __init__(self, source: BinaryIO) -> None:
        self._source = source

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        data = self._source.read() if size is None or size < 0 else self._source.read(size)
        return bytes(data) if data else b""

    def readinto(self, b: Any) -> int:
        chunk = self.read(len(b))
        count = len(chunk)
        b[:count] = chunk
        return count

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return int(self._source.seek(offset, whence))

    def tell(self) -> int:
        return int(self._source.tell())

    def close(self) -> None:
        # The outer caller owns the underlying stream lifecycle.
        return None


def _is_retryable_pre_connect_error(exc: BaseException) -> bool:
    """Return True only when TCP/DNS/TLS connection setup failed before any HTTP bytes were sent."""
    return isinstance(exc, aiohttp.ClientConnectorError) and not isinstance(
        exc,
        aiohttp.ClientConnectorCertificateError,
    )


def _exception_socket_codes(exc: BaseException) -> tuple[int | None, int | None]:
    """Extract privacy-safe numeric errno/winerror codes without hostnames or bodies."""
    os_err = getattr(exc, "os_error", None)
    target = os_err if isinstance(os_err, BaseException) else exc
    errno_val = getattr(target, "errno", None)
    winerror_val = getattr(target, "winerror", None)
    safe_errno = errno_val if isinstance(errno_val, int) and not isinstance(errno_val, bool) else None
    safe_winerror = winerror_val if isinstance(winerror_val, int) and not isinstance(winerror_val, bool) else None
    return safe_errno, safe_winerror


def _clear_session_dns_cache(session: Any, url: str) -> None:
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        return
    clear = getattr(session, "clear_dns_cache", None)
    if callable(clear):
        with contextlib.suppress(Exception):
            clear(host, port)
        return
    connector = getattr(session, "connector", None)
    connector_clear = getattr(connector, "clear_dns_cache", None)
    if callable(connector_clear):
        with contextlib.suppress(Exception):
            connector_clear(host, port)


def _seekable_initial_position(audio_source: bytes | BinaryIO) -> int | None:
    if isinstance(audio_source, (bytes, bytearray, memoryview)):
        return 0
    seekable = getattr(audio_source, "seekable", None)
    tell = getattr(audio_source, "tell", None)
    seek = getattr(audio_source, "seek", None)
    if not (callable(tell) and callable(seek)):
        return None
    if callable(seekable):
        try:
            if not seekable():
                return None
        except Exception:
            return None
    try:
        return int(tell())
    except Exception:
        return None


async def transcribe_azure_mai_file(
    *,
    audio_path: Path,
    session: aiohttp.ClientSession,
    speech_key: str,
    region: str,
    content_type: str,
    language: Language | str | None,
    model: str | None = None,
    custom_vocab: str | None = None,
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    raw_transport: AzureMaiRawTransport | None = None,
    request_word_timestamps: bool = False,
    on_success: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """One explicit text-only recovery after Azure rejects native diarization.

    Never replay transport ambiguity, timeouts, or generic service errors.
    Reopen the file: aiohttp owns and closes each multipart upload stream.
    The durable outer job fence remains active across both requests.
    """
    fallback = False

    def apply_fallback_marker(payload: dict[str, Any]) -> None:
        # This marker belongs to Scriber, never to the provider response.
        payload.pop(AZURE_MAI_DIARIZATION_FALLBACK_KEY, None)
        if fallback:
            payload[AZURE_MAI_DIARIZATION_FALLBACK_KEY] = "diarization_unavailable"

    async def receive_success(payload: dict[str, Any]) -> None:
        apply_fallback_marker(payload)
        if on_success is not None:
            await on_success(payload)

    for attempt in range(2):
        try:
            with audio_path.open("rb") as audio:
                payload = await transcribe_with_azure_mai(
                    session=session,
                    speech_key=speech_key,
                    region=region,
                    audio_source=audio,
                    filename=audio_path.name,
                    content_type=content_type,
                    language=language,
                    model=model,
                    custom_vocab=custom_vocab,
                    transcribe_style="clean" if fallback else None,
                    diarize=diarize and not fallback,
                    on_progress=on_progress,
                    timeout_secs=timeout_secs,
                    raw_transport=raw_transport,
                    request_word_timestamps=request_word_timestamps,
                    on_success=receive_success if on_success is not None else None,
                )
            apply_fallback_marker(payload)
            return payload
        except ProviderTransportError as exc:
            if not (
                attempt == 0
                and diarize
                and azure_mai_model(model).casefold() in AZURE_MAI_STRUCTURED_MODELS
                and exc.status == 503
                and exc.code == "diarization_unavailable"
            ):
                raise
            fallback = True
            logger.warning("Azure MAI native diarization unavailable; attempting one clean text-only transcription")
            report_progress(on_progress, "Speaker diarization unavailable; transcribing without speaker labels...")
    raise AssertionError("unreachable MAI transcription attempt")


async def transcribe_azure_mai_file_parts(
    *,
    audio_path: Path,
    session: aiohttp.ClientSession,
    speech_key: str,
    region: str,
    content_type: str,
    language: Language | str | None,
    model: str | None = None,
    custom_vocab: str | None = None,
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    on_part_progress: PartProgressCallback | None = None,
    timeout_secs: float = 900.0,
    raw_transport: AzureMaiRawTransport | None = None,
    checkpoint: Any = None,
    prepared_audio: PreparedProviderAudio | None = None,
) -> dict[str, Any]:
    """Bound MP3 parts and fitting frozen, verified WAV/FLAC requests."""
    from src.file_transcription_parts import transcribe_mp3_parts, validate_part_result
    from src.openrouter_audio import OpenRouterAudioPart

    selected_model = azure_mai_model(model)
    words = selected_model.casefold() in AZURE_MAI_STRUCTURED_MODELS

    async def transcribe(part: OpenRouterAudioPart) -> dict[str, Any]:
        def progress(message: str) -> None:
            report_progress(
                on_progress,
                f"Transcribing part {part.index} of {part.count}..." if part.count > 1 else message,
            )

        async def receive_success(payload: dict[str, Any]) -> None:
            validate_part_result("azure_mai", payload)
            await checkpoint.save_success(part.index, payload)

        return await transcribe_azure_mai_file(
            audio_path=part.path,
            session=session,
            speech_key=speech_key,
            region=region,
            content_type=content_type,
            language=language,
            model=selected_model,
            custom_vocab=custom_vocab,
            diarize=diarize,
            on_progress=progress,
            timeout_secs=timeout_secs,
            raw_transport=raw_transport,
            request_word_timestamps=words,
            on_success=receive_success if checkpoint else None,
        )

    return await transcribe_mp3_parts(
        source=audio_path,
        provider="azure_mai",
        max_audio_bytes=AZURE_MAI_MAX_AUDIO_BYTES,
        max_duration_ms=AZURE_MAI_MAX_AUDIO_DURATION_MS,
        request_shape={
            "provider": "azure_mai",
            "model": selected_model,
            "api_version": _AZURE_MAI_API_VERSION,
            "region": azure_mai_region(region),
            "language": azure_mai_language_locales(language),
            "word_timestamps": words,
            "diarize": diarize,
            "custom_vocabulary_sha256": hashlib.sha256(
                json.dumps(azure_mai_phrase_list(custom_vocab), ensure_ascii=False).encode("utf-8")
            ).hexdigest(),
        },
        transcribe=transcribe,
        on_part_progress=on_part_progress,
        checkpoint=checkpoint,
        timeout_secs=timeout_secs,
        prepared_audio=prepared_audio,
    )


def _capture_time_mp3_enabled() -> bool:
    # The matched installed 5/15/30/60-second no-regression matrix did not
    # promote this path, so it remains an explicit opt-in.
    return os.getenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", "0").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def azure_mai_region(region: str | None) -> str:
    return (region or _AZURE_MAI_DEFAULT_REGION).strip().lower() or _AZURE_MAI_DEFAULT_REGION


def validate_azure_mai_region(region: str | None, *, model: str | None = None) -> str:
    resolved = azure_mai_region(region)
    selected_model = azure_mai_model(model)
    regions = (
        _AZURE_MAI_SUPPORTED_REGIONS
        if selected_model.casefold() in AZURE_MAI_STRUCTURED_MODELS
        else _AZURE_MAI_LEGACY_REGIONS
    )
    if resolved not in regions:
        allowed = ", ".join(sorted(regions))
        raise ValueError(
            f"Azure MAI Transcribe is not supported in region '{resolved}'. "
            f"Use a Speech/Foundry resource in one of: {allowed}."
        )
    return resolved


def azure_mai_language_locales(language: Language | str | None) -> list[str]:
    if not language:
        return []
    raw = str(language.value if isinstance(language, Language) else language).strip()
    if not raw or raw.lower() == "auto":
        return []
    return [raw]


def azure_mai_model(model: str | None = None) -> str:
    selected = model or Config.AZURE_MAI_MODEL or Config.DEFAULT_AZURE_MAI_MODEL
    return selected.strip() or Config.DEFAULT_AZURE_MAI_MODEL


def azure_mai_phrase_list(custom_vocab: str | None = None) -> list[str]:
    raw = custom_vocab if custom_vocab is not None else getattr(Config, "CUSTOM_VOCAB", "")
    return [term.strip() for term in str(raw or "").split(",") if term.strip()]


def azure_mai_transcribe_style(
    transcribe_style: str | None,
    *,
    model: str | None = None,
) -> str | None:
    selected_model = azure_mai_model(model).casefold()
    raw = str(transcribe_style or "").strip().lower()
    structured = selected_model in AZURE_MAI_STRUCTURED_MODELS
    if not raw:
        return "clean" if structured else None
    if not structured and selected_model != "mai-transcribe-1.5":
        raise ValueError(
            "Azure MAI transcribeStyle requires mai-transcribe-1.5, MAI-Transcribe-2 or MAI-Transcribe-2.5"
        )
    supported = {"clean", "verbatim"} if structured else {"verbatim"}
    if raw not in supported:
        allowed = ", ".join(sorted(supported))
        raise ValueError(f"Unsupported Azure MAI transcribeStyle {raw!r}; use one of: {allowed}")
    return raw


def build_azure_mai_definition(
    language: Language | str | None,
    *,
    model: str | None = None,
    custom_vocab: str | None = None,
    transcribe_style: str | None = None,
    diarize: bool = False,
    request_word_timestamps: bool = False,
) -> dict[str, Any]:
    selected_model = azure_mai_model(model)
    definition: dict[str, Any] = {
        "enhancedMode": {
            "enabled": True,
            "model": selected_model,
        }
    }
    locales = azure_mai_language_locales(language)
    if locales:
        definition["locales"] = locales
    phrases = azure_mai_phrase_list(custom_vocab)
    structured = selected_model.casefold() in AZURE_MAI_STRUCTURED_MODELS
    if selected_model.casefold() in _AZURE_MAI_PHRASE_LIST_MODELS and phrases:
        definition["phraseList"] = {"phrases": phrases}
    if structured and diarize:
        definition["diarization"] = {"enabled": True}
    if structured and (diarize or request_word_timestamps):
        definition["enhancedMode"]["modelOptions"] = {"timestamps": "word"}
    selected_style = azure_mai_transcribe_style(transcribe_style, model=selected_model)
    if selected_style is not None:
        if structured:
            definition["enhancedMode"].setdefault("modelOptions", {})["transcribeStyle"] = selected_style
        else:
            definition["enhancedMode"]["transcribeStyle"] = selected_style
    return definition


def azure_mai_content_type(path: Path) -> str:
    return _AZURE_MAI_CONTENT_TYPES.get(path.suffix.lower(), "audio/mpeg")


def _phrase_text(phrase: dict[str, Any]) -> str:
    for key in ("text", "displayText", "display", "lexical"):
        value = str(phrase.get(key) or "").strip()
        if value:
            return value
    return ""


def azure_mai_transcript_payload_to_text(payload: dict[str, Any]) -> str:
    combined = payload.get("combinedPhrases")
    if isinstance(combined, list):
        text = "\n\n".join(
            _phrase_text(item) for item in combined if isinstance(item, dict) and _phrase_text(item)
        ).strip()
        if text:
            return text

    phrases = payload.get("phrases") or payload.get("recognizedPhrases")
    if isinstance(phrases, list):
        text = " ".join(_phrase_text(item) for item in phrases if isinstance(item, dict) and _phrase_text(item)).strip()
        if text:
            return text

    for key in ("text", "displayText", "transcription", "transcript"):
        text = str(payload.get(key) or "").strip()
        if text:
            return text
    return ""


async def _transcode_to_mp3(source_path: Path, target_path: Path) -> Path:
    ffmpeg = require_media_tool("ffmpeg")

    proc = await asyncio.create_subprocess_exec(
        *mp3_transcode_args(ffmpeg, source_path, target_path, bitrate="64k"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_subprocess_kwargs(),
    )
    _, stderr = await communicate_or_kill_on_cancel(
        proc,
        max_stdout_bytes=64 * 1024,
        max_stderr_bytes=1024 * 1024,
    )
    if proc.returncode != 0:
        err = stderr.decode("utf-8", errors="replace").strip() if stderr else ""
        friendly = classify_ffmpeg_stderr(err)
        raise RuntimeError(f"ffmpeg MAI audio transcode failed: {friendly or proc.returncode}")
    if not target_path.exists():
        raise RuntimeError("ffmpeg MAI audio transcode completed but output file is missing.")
    return target_path


async def _pcm_to_mp3(audio_bytes: bytes, sample_rate: int, channels: int) -> bytes:
    mp3_source = await _pcm_stream_to_mp3(
        io.BytesIO(audio_bytes),
        sample_rate=sample_rate,
        channels=channels,
    )
    try:
        return mp3_source.read()
    finally:
        mp3_source.close()


async def _pcm_stream_to_mp3(
    audio_source: BinaryIO,
    *,
    sample_rate: int,
    channels: int,
) -> BinaryIO:
    ffmpeg = require_media_tool("ffmpeg")
    proc = await asyncio.create_subprocess_exec(
        *mp3_encode_pcm_pipe_args(
            ffmpeg,
            input_sample_rate=max(1, int(sample_rate or 16000)),
            input_channels=max(1, int(channels or 1)),
            bitrate="64k",
        ),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_subprocess_kwargs(),
    )
    if proc.stdin is None or proc.stdout is None or proc.stderr is None:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
        raise RuntimeError("ffmpeg MAI PCM encode pipes were not created.")

    # Ownership is transferred to the caller on success and closed locally on failure.
    mp3_file = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024, mode="w+b")  # noqa: SIM115

    async def feed_pcm() -> None:
        audio_source.seek(0)
        try:
            while chunk := await asyncio.to_thread(audio_source.read, 1024 * 1024):
                proc.stdin.write(chunk)
                await proc.stdin.drain()
        except BrokenPipeError, ConnectionResetError:
            pass
        finally:
            proc.stdin.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await proc.stdin.wait_closed()

    async def capture_mp3() -> None:
        while chunk := await proc.stdout.read(64 * 1024):
            mp3_file.write(chunk)

    feed_task = asyncio.create_task(feed_pcm(), name="azure-mai-ffmpeg-feed")
    capture_task = asyncio.create_task(capture_mp3(), name="azure-mai-ffmpeg-capture")
    stderr_task = asyncio.create_task(
        read_stream_limited(proc.stderr),
        name="azure-mai-ffmpeg-stderr",
    )
    try:
        await asyncio.gather(feed_task, capture_task)
        stderr = await stderr_task
        return_code = await proc.wait()
        if return_code != 0:
            err = stderr.decode("utf-8", errors="replace").strip() if stderr else ""
            friendly = classify_ffmpeg_stderr(err)
            raise RuntimeError(f"ffmpeg MAI PCM encode failed: {friendly or return_code}")
        if mp3_file.tell() <= 0:
            raise RuntimeError("ffmpeg MAI PCM encode completed but output audio is empty.")
        mp3_file.seek(0)
        return mp3_file
    except BaseException:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        for task in (feed_task, capture_task, stderr_task):
            task.cancel()
        await asyncio.gather(feed_task, capture_task, stderr_task, return_exceptions=True)
        with contextlib.suppress(Exception):
            await proc.wait()
        mp3_file.close()
        raise


@contextlib.asynccontextmanager
async def prepared_azure_mai_audio_file(source_path: Path):
    if source_path.suffix.lower() in _AZURE_MAI_DIRECT_UPLOAD_EXTENSIONS:
        yield source_path
        return

    with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
        tmp_path = Path(tmp.name)
    try:
        await _transcode_to_mp3(source_path, tmp_path)
        yield tmp_path
    finally:
        tmp_path.unlink(missing_ok=True)


async def _azure_mai_http_raw_transport(
    *,
    session: aiohttp.ClientSession,
    url: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    definition: dict[str, Any],
    speech_key: str,
    timeout_secs: float,
    audio_preparation_implementation: str | None = None,
    on_success_response: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[int, str]:
    # A per-request total replaces aiohttp's session timeouts. Keep the
    # configured connection limits for Live Mic even with a long response budget.
    pool_timeout = getattr(session, "timeout", None) if audio_preparation_implementation else None
    timeout = aiohttp.ClientTimeout(
        total=timeout_secs,
        connect=getattr(pool_timeout, "connect", None),
        sock_connect=getattr(pool_timeout, "sock_connect", None),
    )
    data = aiohttp.FormData()
    data.add_field("audio", audio_source, filename=filename, content_type=content_type)
    data.add_field("definition", json.dumps(definition), content_type="application/json")
    async with session.post(
        url,
        data=data,
        headers={"Ocp-Apim-Subscription-Key": speech_key},
        timeout=timeout,
    ) as resp:
        raw = await read_response_text_limited(resp, 64 * 1024 * 1024)
        if resp.status < 400 and on_success_response is not None:
            # Preserve a complete paid response before response cleanup can
            # deliver cancellation, including the file wrapper's metadata.
            await on_success_response(raw)
        return int(resp.status), raw


def _parse_azure_mai_success_response(raw: str) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except Exception:
        return {"text": raw}
    return payload if isinstance(payload, dict) else {}


async def transcribe_with_azure_mai(
    *,
    session: aiohttp.ClientSession,
    speech_key: str,
    region: str,
    audio_source: bytes | BinaryIO,
    filename: str,
    content_type: str,
    language: Language | str | None,
    model: str | None = None,
    custom_vocab: str | None = None,
    transcribe_style: str | None = None,
    diarize: bool = False,
    on_progress: Callable[[str], None] | None = None,
    timeout_secs: float = 900.0,
    raw_transport: AzureMaiRawTransport | None = None,
    on_response_complete: Callable[[], None] | None = None,
    audio_preparation_implementation: str | None = None,
    request_word_timestamps: bool = False,
    on_success: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    region = validate_azure_mai_region(region, model=model)
    url = (
        f"https://{region}.api.cognitive.microsoft.com/"
        f"speechtotext/transcriptions:transcribe?api-version={_AZURE_MAI_API_VERSION}"
    )
    definition = build_azure_mai_definition(
        language,
        model=model,
        custom_vocab=custom_vocab,
        request_word_timestamps=request_word_timestamps,
        transcribe_style=transcribe_style,
        diarize=diarize,
    )

    report_progress(on_progress, "Uploading audio...")
    report_progress(on_progress, "Processing transcription...")
    transport = raw_transport or _azure_mai_http_raw_transport
    received_payload: dict[str, Any] | None = None

    async def receive_success(raw: str) -> None:
        nonlocal received_payload
        if on_response_complete is not None:
            on_response_complete()
        received_payload = _parse_azure_mai_success_response(raw)
        if on_success is not None:
            await on_success(received_payload)

    # Custom raw transports retain their existing tuple/keyword contract.
    # The built-in transport can persist before its response-context cleanup.
    transport_options = (
        {"on_success_response": receive_success} if raw_transport is None and on_success is not None else {}
    )
    initial_position = _seekable_initial_position(audio_source)
    can_retry_pre_connect = initial_position is not None
    deadline = time.monotonic() + max(0.0, float(timeout_secs))
    max_attempts = 1 + len(_AZURE_MAI_PRE_CONNECT_RETRY_DELAYS) if can_retry_pre_connect else 1

    status = 0
    raw = ""
    for attempt in range(max_attempts):
        if attempt > 0 and not isinstance(audio_source, (bytes, bytearray, memoryview)):
            assert initial_position is not None
            audio_source.seek(initial_position)
        attempt_audio: bytes | BinaryIO = (
            cast(BinaryIO, _NonClosingBinaryReader(audio_source))
            if (
                raw_transport is None
                and can_retry_pre_connect
                and not isinstance(audio_source, (bytes, bytearray, memoryview))
            )
            else audio_source
        )
        remaining_timeout = max(1.0, deadline - time.monotonic()) if attempt > 0 else timeout_secs
        try:
            status, raw = await transport(
                session=session,
                url=url,
                audio_source=attempt_audio,
                filename=filename,
                content_type=content_type,
                definition=definition,
                speech_key=speech_key,
                timeout_secs=remaining_timeout,
                audio_preparation_implementation=audio_preparation_implementation,
                **transport_options,
            )
            break
        except Exception as exc:
            if not (_is_retryable_pre_connect_error(exc) and attempt + 1 < max_attempts):
                raise
            delay = _AZURE_MAI_PRE_CONNECT_RETRY_DELAYS[attempt]
            if time.monotonic() + delay >= deadline:
                raise
            os_errno, winerror = _exception_socket_codes(exc)
            logger.warning(
                "Azure MAI pre-connect failed (error_type={}, os_errno={}, winerror={}); "
                "clearing DNS cache and retrying ({}/{})",
                type(exc).__name__,
                os_errno if os_errno is not None else "none",
                winerror if winerror is not None else "none",
                attempt + 2,
                max_attempts,
            )
            _clear_session_dns_cache(session, url)
            await asyncio.sleep(delay)
    # This boundary is intentionally before status handling and JSON parsing:
    # installed performance evidence measures controllable local tail latency
    # from the instant the complete raw provider response is available.
    if on_response_complete is not None and received_payload is None:
        on_response_complete()
    if status >= 400:
        # Azure's MAI gateway sometimes wraps the decoder error in plain text.
        # Retain only the exact allowlisted code, never its response text.
        try:
            error_payload = json.loads(raw[raw.index("{") :])
            error_detail = error_payload.get("error", {}) if isinstance(error_payload, dict) else {}
            response_code = error_detail.get("code") if isinstance(error_detail, dict) else None
        except ValueError, TypeError:
            response_code = None
        safe_code = ""
        if status == 400 and response_code == "invalid_audio":
            safe_code = "unsupported_audio"
        elif status == 503 and response_code == "diarization_unavailable":
            safe_code = "diarization_unavailable"
        raise provider_transport_error(
            "azure_mai",
            "transcription",
            status=status,
            response_body=raw,
            code=safe_code,
        )

    if received_payload is not None:
        return received_payload
    payload = _parse_azure_mai_success_response(raw)
    if on_success is not None:
        await on_success(payload)
    return payload


class AzureMaiTranscribeSTTService(STTService):
    """Pipecat STT service for Azure MAI Transcribe's batch REST API.

    This service buffers audio until a terminal frame, then sends it through
    Azure's Fast Transcription REST API in enhanced mode.
    """

    def __init__(
        self,
        *,
        speech_key: str,
        region: str,
        language: Language | str = "auto",
        model: str | None = None,
        custom_vocab: str | None = None,
        session: aiohttp.ClientSession | None = None,
        on_progress: Callable[[str], None] | None = None,
        audio_passthrough: bool = True,
        raw_transport: AzureMaiRawTransport | None = None,
        on_response_complete: Callable[[], None] | None = None,
        on_encoder_marker: Callable[[str], None] | None = None,
        capture_time_mp3_enabled: bool | None = None,
    ) -> None:
        language_locales = azure_mai_language_locales(language)
        selected_model = azure_mai_model(model)
        super().__init__(
            audio_passthrough=audio_passthrough,
            # Batch REST has no measured streaming latency. Keep Pipecat's
            # conservative metadata value without warning on each dictation.
            ttfs_p99_latency=DEFAULT_TTFS_P99,
            settings=STTSettings(
                model=selected_model,
                language=language_locales[0] if language_locales else None,
            ),
        )
        self._speech_key = speech_key
        self._region = validate_azure_mai_region(region, model=selected_model)
        self._language = language or "auto"
        self._model = selected_model
        self._custom_vocab = (
            str(custom_vocab) if custom_vocab is not None else str(getattr(Config, "CUSTOM_VOCAB", "") or "")
        )
        self._session = session
        self._on_progress = on_progress
        self._raw_transport = raw_transport
        self._on_response_complete = on_response_complete
        self._on_encoder_marker = on_encoder_marker
        self._buffer = self._create_buffer()
        self._buffer_size = 0
        self._sample_rate = 16000
        self._channels = 1
        self._capture_encoder: CaptureTimeFfmpegEncoder | None = None
        self._capture_encoder_enabled = (
            _capture_time_mp3_enabled() if capture_time_mp3_enabled is None else bool(capture_time_mp3_enabled)
        )
        self._capture_encoder_disabled = not self._capture_encoder_enabled
        self._audio_preparation_implementation: str | None = None

    def _create_buffer(self):
        return create_pcm_spool()

    def _reset_buffer(self) -> None:
        capture_encoder = getattr(self, "_capture_encoder", None)
        if capture_encoder is not None:
            capture_encoder.close_nowait()
        self._capture_encoder = None
        self._capture_encoder_disabled = not self._capture_encoder_enabled
        self._audio_preparation_implementation = None
        close_pcm_spool(getattr(self, "_buffer", None))
        self._buffer = self._create_buffer()
        self._buffer_size = 0

    def __del__(self) -> None:
        capture_encoder = getattr(self, "_capture_encoder", None)
        if capture_encoder is not None:
            capture_encoder.close_nowait()
        close_pcm_spool(getattr(self, "_buffer", None))

    def _create_capture_encoder(
        self,
        *,
        sample_rate: int,
        channels: int,
    ) -> CaptureTimeFfmpegEncoder:
        ffmpeg = require_media_tool("ffmpeg")
        return CaptureTimeFfmpegEncoder(
            mp3_encode_pcm_pipe_args(
                ffmpeg,
                input_sample_rate=max(1, int(sample_rate)),
                input_channels=max(1, int(channels)),
                bitrate="64k",
            ),
            sample_rate=sample_rate,
            channels=channels,
        )

    def _offer_capture_encoded_frame(self, audio: bytes) -> None:
        if self._capture_encoder_disabled or not audio:
            return
        if self._capture_encoder is None:
            try:
                self._capture_encoder = self._create_capture_encoder(
                    sample_rate=self._sample_rate,
                    channels=self._channels,
                )
            except Exception as exc:
                self._capture_encoder_disabled = True
                logger.warning(
                    "Azure MAI capture-time MP3 unavailable; retaining PCM fallback ({})",
                    type(exc).__name__,
                )
                return
        if not self._capture_encoder.offer(
            audio,
            sample_rate=self._sample_rate,
            channels=self._channels,
        ):
            self._capture_encoder_disabled = True
            logger.warning(
                "Azure MAI capture-time MP3 invalidated; retaining PCM fallback ({})",
                self._capture_encoder.error_code or "localCandidateUnavailable",
            )

    async def _finish_capture_encoder(self) -> BinaryIO | None:
        encoder = self._capture_encoder
        self._capture_encoder = None
        if encoder is None or self._capture_encoder_disabled:
            if encoder is not None:
                await encoder.abort()
            return None
        try:
            return await encoder.finish()
        except Exception as exc:
            reason = str(exc) if isinstance(exc, CaptureTimeEncoderError) else type(exc).__name__
            logger.warning(
                "Azure MAI capture-time MP3 failed before upload; using PCM fallback ({})",
                reason,
            )
            return None

    async def _abort_capture_encoder(self) -> None:
        encoder = self._capture_encoder
        self._capture_encoder = None
        if encoder is not None:
            await encoder.abort()

    def _emit_encoder_marker(self, marker: str) -> None:
        callback = self._on_encoder_marker
        if callback is None:
            return
        try:
            callback(marker)
        except Exception:
            logger.debug("Azure MAI encoder marker callback failed")

    async def _transcribe_bytes(self, audio_bytes: bytes) -> str:
        mp3_bytes = await _pcm_to_mp3(
            audio_bytes,
            sample_rate=self._sample_rate,
            channels=self._channels,
        )
        return await self._transcribe_mp3(mp3_bytes)

    async def _transcribe_mp3(self, mp3_source: bytes | BinaryIO) -> str:
        # A known-size bytes payload avoids an executor dispatch per read.
        # Only inspect the in-memory backing store of our finished encoder
        # spools. Never read a file on the event loop or alter replay input.
        if self._raw_transport is None and isinstance(mp3_source, tempfile.SpooledTemporaryFile):
            memory = getattr(mp3_source, "_file", None)
            if isinstance(memory, io.BytesIO) and memory.tell() == 0:
                with memory.getbuffer() as view:
                    size = view.nbytes
                if 0 < size <= _LIVE_MP3_INLINE_LIMIT:
                    mp3_source = memory.getvalue()

        async def _call(session: aiohttp.ClientSession) -> dict[str, Any]:
            return await transcribe_with_azure_mai(
                session=session,
                speech_key=self._speech_key,
                region=self._region,
                audio_source=mp3_source,
                filename="audio.mp3",
                content_type="audio/mpeg",
                language=self._language,
                model=self._model,
                custom_vocab=self._custom_vocab,
                on_progress=self._on_progress,
                timeout_secs=900.0,
                raw_transport=self._raw_transport,
                on_response_complete=self._on_response_complete,
                audio_preparation_implementation=(self._audio_preparation_implementation),
            )

        if self._session:
            payload = await _call(self._session)
        else:
            async with aiohttp.ClientSession() as session:
                payload = await _call(session)
        return azure_mai_transcript_payload_to_text(payload)

    def _transcription_frame(self, text: str) -> TranscriptionFrame:
        return TranscriptionFrame(
            text=text,
            user_id=self._user_id or "user",
            timestamp=time_now_iso8601(),
            result=None,
        )

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame]:
        text = (await self._transcribe_bytes(audio)).strip()
        if text:
            yield self._transcription_frame(text)

    async def process_audio_frame(self, frame: AudioRawFrame, direction: FrameDirection):
        if self._muted:
            return

        self._user_id = str(getattr(frame, "user_id", "") or "")
        if not frame.audio:
            logger.warning(f"Empty audio frame received for STT service: {self.name} {frame.num_frames}")
            return

        if getattr(frame, "sample_rate", None):
            self._sample_rate = int(frame.sample_rate or self._sample_rate)
        if getattr(frame, "num_channels", None):
            self._channels = max(1, int(frame.num_channels or self._channels))
        self._buffer_size = await append_pcm_frame(
            self._buffer,
            self._buffer_size,
            frame.audio,
        )
        self._offer_capture_encoded_frame(frame.audio)

    async def _flush_transcription(self, direction: FrameDirection) -> None:
        if not self._buffer_size:
            return

        report_progress(self._on_progress, "Transcribing...")
        self._emit_encoder_marker("encoder_tail_started")
        try:
            mp3_source = await self._finish_capture_encoder()
            if mp3_source is None:
                self._audio_preparation_implementation = "post_stop_ffmpeg_mp3_v1"
                mp3_source = await _pcm_stream_to_mp3(
                    self._buffer,
                    sample_rate=self._sample_rate,
                    channels=self._channels,
                )
            else:
                self._audio_preparation_implementation = "capture_time_ffmpeg_mp3_v1"
        finally:
            self._emit_encoder_marker("encoder_tail_completed")
        try:
            text = (await self._transcribe_mp3(mp3_source)).strip()
        finally:
            mp3_source.close()
            self._audio_preparation_implementation = None
        if text:
            await self.push_frame(self._transcription_frame(text), direction)

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if not isinstance(frame, (EndFrame, StopFrame, CancelFrame)):
            await super().process_frame(frame, direction)
            return

        await AIService.process_frame(self, frame, direction)
        if isinstance(frame, CancelFrame):
            await self._abort_capture_encoder()
            self._reset_buffer()
            await self.push_frame(frame, direction)
            return
        try:
            if getattr(self, "_skip_terminal_transcription", False):
                logger.info("Azure MAI: skipping terminal transcription for silent recording")
                await self._abort_capture_encoder()
                await self.push_frame(frame, direction)
                return
            await self._flush_transcription(direction)
        except Exception as exc:
            info = provider_user_error("azure_mai", exc)
            os_errno, winerror = _exception_socket_codes(exc)
            logger.error(
                "Azure MAI transcription failed (error_type={}, code={}, os_errno={}, winerror={})",
                type(exc).__name__,
                info.code or "unknown",
                os_errno if os_errno is not None else "none",
                winerror if winerror is not None else "none",
            )
            await self.push_frame(
                ErrorFrame(error=f"azure mai error: {info.message}"),
                direction,
            )
        finally:
            self._reset_buffer()
        await self.push_frame(frame, direction)
