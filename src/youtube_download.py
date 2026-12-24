from __future__ import annotations

import asyncio
import html
import importlib
import json
import math
import re
import shutil
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from src.audio_prepare import AudioFormatProbeError, probe_audio_input_file
from src.core.provider_audio_formats import AudioInputFormat
from src.runtime.ffmpeg_commands import classify_ffmpeg_stderr, ffprobe_video_stream_args, webm_opus_transcode_args
from src.runtime.media_tools import find_media_tool, require_media_tool
from src.runtime.subprocess_utils import communicate_or_kill_on_cancel, hidden_subprocess_kwargs
from src.youtube_session import attach_youtube_session, youtube_session


class YouTubeDownloadError(RuntimeError):
    def public_message(self) -> str:
        """Map extractor diagnostics to fixed recovery hints without persisting URLs or local paths."""
        text = re.sub(r"https?://\S+", "", str(self)[:2048], flags=re.IGNORECASE).lower()
        auth = _youtube_auth_error(text)
        if auth:
            return auth
        if "private video" in text or "video is private" in text or "members-only" in text or "members only" in text:
            return "This is a private video or requires channel membership."
        if "youtube requires sign-in" in text or "login required" in text or "sign in to watch" in text:
            return _SIGN_IN_MESSAGE
        if "youtube rejected playback extraction" in text or ("cookie" in text and "expired" in text):
            return _SESSION_REJECTED_MESSAGE
        if any(
            token in text
            for token in (
                "unavailable in your country",
                "not available in your country",
                "video unavailable",
                "removed",
                "taken down",
                "video is not available",
                "drm protected",
            )
        ):
            return "This video is unavailable."
        if "no space left" in text or "disk full" in text or "winerror 112" in text:
            return "Not enough disk space for the YouTube download."
        for tool in ("ffmpeg", "ffprobe", "yt-dlp"):
            if tool in text and any(
                token in text
                for token in (
                    "not found",
                    "is required",
                    "not installed",
                    "runtime is unavailable",
                    "library is required",
                )
            ):
                return f"{tool} not found."
        if "timed out" in text or "timeout" in text:
            return "YouTube download timed out."
        if "429" in text or "too many requests" in text:
            return "YouTube download temporarily rate limited."
        if any(
            token in text
            for token in (
                "getaddrinfo",
                "connection",
                "could not connect",
                "name resolution",
                "network",
                "resolve host",
                "failed to resolve",
                "internet disconnected",
            )
        ):
            return "Could not connect to YouTube."
        return "YouTube download failed."


_SIGN_IN_MESSAGE = "YouTube requires sign-in. Connect your YouTube account below to continue."
_SESSION_REJECTED_MESSAGE = "YouTube rejected playback extraction. Connect a fresh YouTube sign-in below to try again."


def _requires_youtube_sign_in(message: str) -> bool:
    normalized = message.lower().replace("’", "'")
    return "sign in to confirm you're not a bot" in normalized or "sign in to confirm your age" in normalized


def _youtube_auth_error(message: str) -> str | None:
    if _requires_youtube_sign_in(message):
        return _SIGN_IN_MESSAGE
    if "the page needs to be reloaded" in message.lower():
        return _SESSION_REJECTED_MESSAGE
    return None


@dataclass(frozen=True)
class YouTubeCaptionCue:
    start_ms: int
    end_ms: int
    text: str
    alignment_quality: str = "provider_segment"


@dataclass(frozen=True)
class YouTubeTranscript:
    text: str
    language: str
    is_automatic: bool
    cues: tuple[YouTubeCaptionCue, ...] = ()
    duration_seconds: float | None = None


_AUDIO_ONLY_FORMAT = "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio"
_FORMAT_SELECTORS = (
    _AUDIO_ONLY_FORMAT,
    "bestaudio/best[acodec!=none]",
    "best[ext=webm][acodec!=none]/best[ext=mp4][acodec!=none]/best[acodec!=none]",
)
_CONCURRENT_FRAGMENT_DOWNLOADS = 4
_MAX_CAPTION_BYTES = 16 * 1024 * 1024
_CAPTION_FORMAT_PRIORITY = {"json3": 0, "vtt": 1, "srv3": 2, "ttml": 3}


def _apply_youtube_only_runtime_policy() -> None:
    policy = importlib.import_module("backend_runtime.yt_dlp_policy")
    apply_policy = policy.apply_youtube_only_runtime_policy
    apply_policy()
    from src.yt_dlp_client_compat import apply_youtube_client_compat_overrides

    apply_youtube_client_compat_overrides()


class DownloadProgress:
    """Progress information for YouTube download."""

    def __init__(self):
        self.percent: float = 0.0
        self.downloaded_bytes: int = 0
        self.total_bytes: int = 0
        self.total_is_estimate: bool = False
        self.speed: str = ""  # e.g., "1.5MiB/s"
        self.speed_bytes: float = 0.0  # bytes per second
        self.eta: str = ""  # e.g., "00:15"
        self.eta_seconds: int = 0
        self.status: str = ""  # "downloading", "finished", etc.
        self.retry_attempt: int = 0
        self.retry_max_attempts: int = 0
        self.retry_delay_seconds: float = 0.0


def _report_download_retry(
    on_progress: Callable[[DownloadProgress], None] | None,
    *,
    attempt: int,
    max_attempts: int,
    delay_seconds: float,
) -> None:
    if on_progress is None:
        return
    progress = DownloadProgress()
    progress.status = "retrying"
    progress.retry_attempt = attempt
    progress.retry_max_attempts = max_attempts
    progress.retry_delay_seconds = delay_seconds
    try:
        on_progress(progress)
    except Exception as exc:
        logger.debug("YouTube retry progress callback failed: {}", type(exc).__name__)


def _format_bytes(num_bytes: float) -> str:
    """Format bytes into human-readable string."""
    for unit in ["B", "KiB", "MiB", "GiB"]:
        if abs(num_bytes) < 1024.0:
            return f"{num_bytes:.1f}{unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f}TiB"


def _format_eta(seconds: int) -> str:
    """Format ETA seconds into MM:SS or HH:MM:SS."""
    if seconds < 0:
        return "Unknown"
    if seconds < 3600:
        return f"{seconds // 60:02d}:{seconds % 60:02d}"
    return f"{seconds // 3600}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


def _require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        try:
            require_media_tool(tool)
        except RuntimeError as exc:
            raise YouTubeDownloadError(str(exc)) from exc


def _is_forbidden_error(message: str) -> bool:
    text = (message or "").lower()
    return "403" in text or "forbidden" in text


def _is_format_unavailable_error(message: str) -> bool:
    text = (message or "").lower()
    return "requested format is not available" in text


def _has_no_usable_format(message: str) -> bool:
    return _is_format_unavailable_error(message) or "no video formats found" in (message or "").lower()


def _normalize_caption_language(value: str | None) -> str:
    return str(value or "").strip().lower().replace("_", "-")


def _caption_language_candidates(
    tracks: dict[str, Any],
    *,
    preferred_language: str,
    source_language: str,
    automatic: bool,
) -> list[str]:
    available = [str(key) for key, value in tracks.items() if key != "live_chat" and isinstance(value, list) and value]
    normalized = {key: _normalize_caption_language(key) for key in available}
    preferred = _normalize_caption_language(preferred_language)
    source = _normalize_caption_language(source_language)
    requested = [] if preferred in {"", "auto"} else [preferred]
    if source:
        requested.insert(0, source)

    ranked: list[str] = []

    def add_matching(language: str, *, original_first: bool = False) -> None:
        if not language:
            return
        exact = [key for key in available if normalized[key] == language]
        originals = [key for key in available if normalized[key] == f"{language}-orig"]
        regional = [key for key in available if normalized[key].startswith(f"{language}-") and key not in originals]
        for key in originals + exact + regional if original_first else exact + originals + regional:
            if key not in ranked:
                ranked.append(key)

    for language in requested:
        add_matching(language, original_first=automatic)

    if automatic:
        for key in available:
            if normalized[key].endswith("-orig") and key not in ranked:
                ranked.append(key)

    for key in available:
        if key not in ranked:
            ranked.append(key)
    return ranked


def _select_caption_track(
    info: dict[str, Any],
    *,
    preferred_language: str,
) -> tuple[str, bool, dict[str, Any]] | None:
    source_language = str(info.get("language") or info.get("original_language") or "")
    for field_name, automatic in (("subtitles", False), ("automatic_captions", True)):
        tracks = info.get(field_name)
        if not isinstance(tracks, dict):
            continue
        for language in _caption_language_candidates(
            tracks,
            preferred_language=preferred_language,
            source_language=source_language,
            automatic=automatic,
        ):
            formats = tracks.get(language)
            if not isinstance(formats, list):
                continue
            candidates = [item for item in formats if isinstance(item, dict) and str(item.get("url") or "").strip()]
            if not candidates:
                continue
            candidates.sort(
                key=lambda item: _CAPTION_FORMAT_PRIORITY.get(
                    str(item.get("ext") or "").strip().lower(),
                    100,
                )
            )
            return language, automatic, candidates[0]
    return None


def _clean_caption_text(value: str) -> str:
    value = html.unescape(value or "")
    value = re.sub(r"<[^>]+>", "", value)
    return re.sub(r"[ \t\r\f\v]+", " ", value).strip()


def _caption_text_from_json3_bytes(payload: bytes) -> str:
    data = json.loads(payload.decode("utf-8-sig", errors="replace"))
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return ""
    lines: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        segments = event.get("segs")
        if not isinstance(segments, list):
            continue
        raw_text = "".join(str(segment.get("utf8") or "") for segment in segments if isinstance(segment, dict))
        for raw_line in raw_text.splitlines() or [raw_text]:
            line = _clean_caption_text(raw_line)
            if line and (not lines or line != lines[-1]):
                lines.append(line)
    return "\n".join(lines).strip()


def _caption_text_from_vtt_bytes(payload: bytes) -> str:
    text = payload.decode("utf-8-sig", errors="replace")
    lines: list[str] = []
    in_note = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith(("NOTE", "STYLE", "REGION")):
            in_note = True
            continue
        if in_note:
            if not stripped:
                in_note = False
            continue
        if (
            not stripped
            or stripped == "WEBVTT"
            or "-->" in stripped
            or stripped.isdigit()
            or stripped.startswith("Kind:")
            or stripped.startswith("Language:")
        ):
            continue
        line = _clean_caption_text(stripped)
        if line and (not lines or line != lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()


def _caption_milliseconds(value: Any, *, allow_zero: bool) -> int | None:
    """Parse an upstream millisecond value without accepting booleans/NaN."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        milliseconds = float(value)
    except TypeError, ValueError, OverflowError:
        return None
    if not (milliseconds >= 0.0 and milliseconds < float("inf")):
        return None
    rounded = round(milliseconds)
    if rounded < 0 or (rounded == 0 and not allow_zero):
        return None
    return rounded


def _clean_caption_cue_text(value: str) -> str:
    """Normalize transport markup while retaining the spoken word order."""
    cleaned_lines = [_clean_caption_text(line) for line in str(value or "").splitlines()]
    return " ".join(line for line in cleaned_lines if line).strip()


def _normalize_caption_cues(
    cues: list[YouTubeCaptionCue],
) -> tuple[YouTubeCaptionCue, ...]:
    """Apply only conservative, local rolling-caption normalization.

    YouTube automatic captions can repeat an immediately preceding overlapping
    cue, or extend it with a literal suffix. Exact duplicates may be coalesced;
    an exact-prefix extension may have only that prefix removed. Both operations
    are marked estimated because the resulting text/timing is synthesized.
    Time-separated repetitions are deliberately preserved.
    """
    normalized: list[YouTubeCaptionCue] = []
    for cue in cues:
        if cue.end_ms <= cue.start_ms or not cue.text:
            continue
        if not normalized:
            normalized.append(cue)
            continue

        previous = normalized[-1]
        overlaps = cue.start_ms < previous.end_ms
        if overlaps and cue.text == previous.text:
            normalized[-1] = YouTubeCaptionCue(
                start_ms=min(previous.start_ms, cue.start_ms),
                end_ms=max(previous.end_ms, cue.end_ms),
                text=previous.text,
                # Coalescing changes both the provider's segmentation and its
                # timing boundary, so the merged cue is derived evidence.
                alignment_quality="estimated",
            )
            continue

        if overlaps and cue.text.startswith(previous.text):
            suffix = cue.text[len(previous.text) :]
            # Requiring literal whitespace prevents unsafe transformations such
            # as treating "I" as the rolling prefix of "I'm".
            if suffix and suffix[0].isspace():
                suffix = suffix.strip()
                if suffix:
                    cue = YouTubeCaptionCue(
                        start_ms=cue.start_ms,
                        end_ms=cue.end_ms,
                        text=suffix,
                        alignment_quality="estimated",
                    )

        normalized.append(cue)
    return tuple(normalized)


def _caption_cues_from_json3_bytes(payload: bytes) -> tuple[YouTubeCaptionCue, ...]:
    try:
        data = json.loads(payload.decode("utf-8-sig", errors="replace"))
    except json.JSONDecodeError, UnicodeError:
        return ()
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return ()

    pending: list[tuple[int, int | None, str]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        start_ms = _caption_milliseconds(event.get("tStartMs"), allow_zero=True)
        if start_ms is None:
            continue
        segments = event.get("segs")
        if not isinstance(segments, list):
            continue
        raw_text = "".join(str(segment.get("utf8") or "") for segment in segments if isinstance(segment, dict))
        text = _clean_caption_cue_text(raw_text)
        if not text:
            continue
        duration_ms = _caption_milliseconds(
            event.get("dDurationMs"),
            allow_zero=False,
        )
        pending.append((start_ms, duration_ms, text))

    cues: list[YouTubeCaptionCue] = []
    for index, (start_ms, duration_ms, text) in enumerate(pending):
        quality = "provider_segment"
        if duration_ms is not None:
            end_ms = start_ms + duration_ms
        else:
            end_ms = next(
                (
                    next_start
                    for next_start, _next_duration, _next_text in pending[index + 1 :]
                    if next_start > start_ms
                ),
                None,
            )
            if end_ms is None:
                continue
            quality = "estimated"
        if end_ms <= start_ms:
            continue
        cues.append(
            YouTubeCaptionCue(
                start_ms=start_ms,
                end_ms=end_ms,
                text=text,
                alignment_quality=quality,
            )
        )
    return _normalize_caption_cues(cues)


_VTT_TIMESTAMP_RE = re.compile(
    r"^(?:(?P<hours>\d{1,3}):)?(?P<minutes>\d{2}):(?P<seconds>\d{2})[.,](?P<milliseconds>\d{3})$"
)


def _vtt_timestamp_milliseconds(value: str) -> int | None:
    match = _VTT_TIMESTAMP_RE.fullmatch(value.strip())
    if match is None:
        return None
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes"))
    seconds = int(match.group("seconds"))
    milliseconds = int(match.group("milliseconds"))
    if minutes >= 60 or seconds >= 60:
        return None
    return (((hours * 60) + minutes) * 60 + seconds) * 1000 + milliseconds


def _caption_cues_from_vtt_bytes(payload: bytes) -> tuple[YouTubeCaptionCue, ...]:
    lines = payload.decode("utf-8-sig", errors="replace").splitlines()
    cues: list[YouTubeCaptionCue] = []
    index = 0
    in_metadata_block = False
    while index < len(lines):
        timing_line = lines[index].strip()
        if in_metadata_block:
            in_metadata_block = bool(timing_line)
            index += 1
            continue
        if timing_line.startswith(("NOTE", "STYLE", "REGION")):
            in_metadata_block = True
            index += 1
            continue
        if "-->" not in timing_line:
            index += 1
            continue

        start_token, end_and_settings = timing_line.split("-->", 1)
        end_tokens = end_and_settings.strip().split()
        start_ms = _vtt_timestamp_milliseconds(start_token)
        end_ms = _vtt_timestamp_milliseconds(end_tokens[0]) if end_tokens else None

        index += 1
        text_lines: list[str] = []
        while index < len(lines):
            stripped = lines[index].strip()
            if not stripped:
                index += 1
                break
            if "-->" in stripped:
                # A malformed missing separator must not swallow the next cue.
                break
            text_lines.append(stripped)
            index += 1

        text = _clean_caption_cue_text("\n".join(text_lines))
        if start_ms is None or end_ms is None or end_ms <= start_ms or not text:
            continue
        cues.append(
            YouTubeCaptionCue(
                start_ms=start_ms,
                end_ms=end_ms,
                text=text,
            )
        )
    return _normalize_caption_cues(cues)


def _parse_caption_payload(
    payload: bytes,
    extension: str,
) -> tuple[YouTubeCaptionCue, ...]:
    extension = extension.strip().lower()
    if extension == "json3":
        return _caption_cues_from_json3_bytes(payload)
    if extension == "vtt":
        return _caption_cues_from_vtt_bytes(payload)
    return ()


async def download_youtube_transcript(
    url: str,
    *,
    preferred_language: str = "auto",
) -> YouTubeTranscript | None:
    """Return YouTube-provided captions without downloading media.

    Manual subtitles are preferred over automatic captions. ``None`` means
    that the video has no usable caption track, so callers can fall back to
    the normal audio transcription path.
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Missing URL")

    def _extract() -> YouTubeTranscript | None:
        try:
            import yt_dlp
            from yt_dlp.networking import Request

            from src.yt_dlp_client_compat import skip_media_url_challenges
        except ImportError as exc:
            raise YouTubeDownloadError("yt-dlp not installed") from exc

        _apply_youtube_only_runtime_policy()

        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "ignore_no_formats_error": True,
            "socket_timeout": 15,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_retries": 3,
            "allowed_extractors": [r"youtube.*"],
            "remote_components": [],
            "js_runtimes": {},
        }
        quickjs_path = find_media_tool("qjs")
        if quickjs_path:
            options["js_runtimes"] = {"quickjs": {"path": quickjs_path}}

        with yt_dlp.YoutubeDL(options) as ydl:
            # The extractor reads the session cookies while it initializes.
            attach_youtube_session(ydl)
            skip_media_url_challenges(ydl)
            info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                return None
            selected = _select_caption_track(
                info,
                preferred_language=preferred_language,
            )
            if selected is None:
                return None
            language, automatic, caption_format = selected
            request = Request(
                str(caption_format["url"]),
                headers=caption_format.get("http_headers") or info.get("http_headers") or {},
            )
            with ydl.urlopen(request) as response:
                payload = response.read(_MAX_CAPTION_BYTES + 1)
            if len(payload) > _MAX_CAPTION_BYTES:
                raise YouTubeDownloadError("YouTube caption track is unexpectedly large")
            cues = _parse_caption_payload(
                payload,
                str(caption_format.get("ext") or "vtt"),
            )
            if not cues:
                return None
            text = "\n".join(cue.text for cue in cues).strip()
            raw_duration = info.get("duration")
            duration_seconds = (
                float(raw_duration)
                if (
                    not isinstance(raw_duration, bool)
                    and isinstance(raw_duration, (int, float))
                    and math.isfinite(float(raw_duration))
                    and raw_duration >= 0
                )
                else max(cue.end_ms for cue in cues) / 1000.0
            )
            return YouTubeTranscript(
                text=text,
                language=language,
                is_automatic=automatic,
                cues=cues,
                duration_seconds=duration_seconds,
            )

    try:
        return await asyncio.to_thread(_extract)
    except asyncio.CancelledError:
        raise
    except YouTubeDownloadError:
        raise
    except Exception as exc:
        auth_error = _youtube_auth_error(str(exc))
        if auth_error:
            raise YouTubeDownloadError(auth_error) from None
        raise YouTubeDownloadError(f"Failed to read YouTube captions: {exc}") from exc


async def _has_video_stream(path: Path) -> bool:
    """Validate downloaded media and report whether it also contains video."""
    ffprobe = find_media_tool("ffprobe")
    if not ffprobe:
        raise YouTubeDownloadError("ffprobe is required to validate downloaded YouTube audio.")

    proc = await asyncio.create_subprocess_exec(
        *ffprobe_video_stream_args(ffprobe, path, include_all_streams=True),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_subprocess_kwargs(),
    )
    stdout_b, stderr_b = await communicate_or_kill_on_cancel(
        proc,
        max_stdout_bytes=64 * 1024,
        max_stderr_bytes=1024 * 1024,
    )
    stderr = (stderr_b or b"").decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        friendly = classify_ffmpeg_stderr(stderr)
        raise YouTubeDownloadError(
            "Downloaded YouTube media is incomplete or corrupted: "
            f"{friendly or f'ffprobe exited with code {proc.returncode}'}"
        )

    stream_types = {
        line.strip().lower()
        for line in (stdout_b or b"").decode("utf-8", errors="replace").splitlines()
        if line.strip()
    }
    if "audio" not in stream_types:
        raise YouTubeDownloadError("Downloaded YouTube media does not contain an audio stream.")
    return "video" in stream_types


async def _extract_audio_track(source_path: Path) -> Path:
    """Transcode media to audio-only WebM/Opus."""
    try:
        ffmpeg = require_media_tool("ffmpeg")
    except RuntimeError as exc:
        raise YouTubeDownloadError(str(exc)) from exc

    if source_path.suffix.lower() == ".webm":
        target_path = source_path.with_name(f"{source_path.stem}.audio.webm")
    else:
        target_path = source_path.with_suffix(".webm")
    proc = await asyncio.create_subprocess_exec(
        *webm_opus_transcode_args(ffmpeg, source_path, target_path, bitrate="64k"),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **hidden_subprocess_kwargs(),
    )
    _stdout_b, stderr_b = await communicate_or_kill_on_cancel(
        proc,
        max_stdout_bytes=64 * 1024,
        max_stderr_bytes=1024 * 1024,
    )
    if proc.returncode != 0 or not target_path.exists():
        err_msg = (stderr_b or b"").decode("utf-8", errors="replace").strip()
        friendly = classify_ffmpeg_stderr(err_msg)
        raise YouTubeDownloadError(
            f"Failed to extract audio from downloaded video: {friendly or f'exit code {proc.returncode}'}"
        )
    return target_path


async def _is_exact_webm_opus(path: Path) -> bool:
    """Attest both the WebM container and Opus codec off the event loop."""

    try:
        probe = await asyncio.to_thread(probe_audio_input_file, path)
    except (AudioFormatProbeError, RuntimeError) as exc:
        raise YouTubeDownloadError("Downloaded YouTube audio has an unverified container/codec pair.") from exc
    return probe.audio_format == AudioInputFormat.WEBM_OPUS


async def _ensure_audio_only_file(path: Path) -> Path:
    """Guarantee that returned file is audio-only, exact WebM/Opus."""
    suffix = path.suffix.lower()
    if suffix == ".webm":
        if not await _has_video_stream(path):
            if await _is_exact_webm_opus(path):
                return path
            logger.info(
                "Downloaded WEBM audio is not Opus; normalizing the exact codec: {}",
                path.name,
            )
        else:
            logger.info(
                "Downloaded WEBM contains video stream; extracting audio only: {}",
                path.name,
            )
    else:
        logger.info(f"Normalizing downloaded media to audio-only WebM: {path.name}")

    audio_path = await _extract_audio_track(path)
    if await _has_video_stream(audio_path):
        audio_path.unlink(missing_ok=True)
        raise YouTubeDownloadError("Normalized YouTube audio unexpectedly still contains a video stream.")
    if not await _is_exact_webm_opus(audio_path):
        audio_path.unlink(missing_ok=True)
        raise YouTubeDownloadError("Normalized YouTube audio is not the required WebM/Opus representation.")
    try:
        if path != audio_path:
            path.unlink(missing_ok=True)
    except Exception as exc:
        logger.debug(f"Could not remove original downloaded file ({path.name}): {exc}")
    return audio_path


async def download_youtube_audio(
    url: str,
    *,
    output_dir: str | Path,
    on_progress: Callable[[DownloadProgress], None] | None = None,
) -> Path:
    """Download a YouTube source and return an audio-only local file path.

    The downloader first tries audio-only selectors, then broader fallbacks for
    videos where strict selectors are unavailable. Any downloaded file that
    contains a video stream is converted to audio before returning.
    """
    url = (url or "").strip()
    if not url:
        raise ValueError("Missing URL")

    _require_ffmpeg()

    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    template = str(out_dir / "%(id)s.%(ext)s")

    # Frozen QuickJS resolution verifies every locked file and runs the bound
    # wrapper self-test.  Keep that synchronous filesystem/process work off the
    # aiohttp event loop, then reuse the exact attested path for both yt-dlp's
    # library path and the subprocess fallback.
    quickjs_path = await asyncio.to_thread(find_media_tool, "qjs")

    # Try to use yt-dlp as a library first (better progress hooks)
    try:
        import time

        import yt_dlp

        from src.yt_dlp_client_compat import skip_challenges_beside_open_audio

        _apply_youtube_only_runtime_policy()

        final_path: Path | None = None
        cancel_event = threading.Event()
        # A library worker cannot be force-killed while blocked inside a socket
        # call. Keep each attempt isolated so a late worker cannot recreate or
        # overwrite files belonging to a retry using the parent job directory.
        library_out_dir = out_dir / f".yt-dlp-{uuid4().hex}"
        library_out_dir.mkdir(parents=True, exist_ok=False)
        library_template = str(library_out_dir / "%(id)s.%(ext)s")

        def progress_hook(d: dict) -> None:
            nonlocal final_path

            if cancel_event.is_set():
                raise YouTubeDownloadError("YouTube download cancelled")

            if on_progress:
                progress = DownloadProgress()
                progress.status = d.get("status", "")

                if d.get("status") == "downloading":
                    # Get progress info
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    downloaded = d.get("downloaded_bytes", 0)
                    speed = d.get("speed") or 0
                    eta = d.get("eta") or 0

                    progress.total_bytes = int(total)
                    progress.total_is_estimate = bool(total and not d.get("total_bytes"))
                    progress.downloaded_bytes = int(downloaded)
                    progress.speed_bytes = float(speed) if speed else 0.0
                    progress.eta_seconds = int(eta) if eta else 0

                    if total > 0:
                        progress.percent = (downloaded / total) * 100

                    if speed:
                        progress.speed = f"{_format_bytes(speed)}/s"

                    if eta and eta > 0:
                        progress.eta = _format_eta(eta)

                    try:
                        on_progress(progress)
                    except Exception as exc:
                        logger.debug("YouTube progress callback failed: {}", type(exc).__name__)

                elif d.get("status") == "finished":
                    progress.percent = 100.0
                    progress.status = "finished"
                    if "filename" in d:
                        final_path = Path(d["filename"])
                    try:
                        on_progress(progress)
                    except Exception as exc:
                        logger.debug("YouTube progress callback failed: {}", type(exc).__name__)

        ydl_opts = {
            # Prefer audio-only formats; fallback selectors are handled in _run_download.
            "format": _FORMAT_SELECTORS[0],
            "outtmpl": library_template,
            "noplaylist": True,
            # No postprocessors - keep original format for speed
            "progress_hooks": [progress_hook],
            "quiet": True,
            "no_warnings": True,
            # The hook above is the single progress channel used by the app.
            # Suppress yt-dlp's terminal renderer so supervised builds do not
            # duplicate every fragment update into backend logs.
            "noprogress": True,
            "socket_timeout": 15,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_retries": 3,
            "allowed_extractors": [r"youtube.*"],
            "remote_components": [],
            "js_runtimes": {},
            # Recent yt-dlp versions select clients based on EJS/runtime and
            # PO-token availability. Do not override those maintained defaults.
            "concurrent_fragment_downloads": _CONCURRENT_FRAGMENT_DOWNLOADS,
        }
        if quickjs_path:
            ydl_opts["js_runtimes"] = {"quickjs": {"path": quickjs_path}}

        def _run_download():
            nonlocal final_path
            max_retries = 3
            last_error = None
            decode_everything = False
            try:
                for format_selector in _FORMAT_SELECTORS:
                    ydl_opts["format"] = format_selector
                    for attempt in range(max_retries):
                        try:
                            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                                attach_youtube_session(ydl)
                                if not decode_everything:
                                    skip_challenges_beside_open_audio(ydl)
                                info = ydl.extract_info(url, download=True)
                                if info:
                                    # Get the final filename (no post-processing, so ext comes from format)
                                    video_id = info.get("id", "video")
                                    ext = info.get("ext", "webm")
                                    final_path = library_out_dir / f"{video_id}.{ext}"
                                return  # Success
                        except Exception as e:
                            last_error = e
                            # An open URL that fails must not be tried alone again.
                            decoded_everything, decode_everything = decode_everything, True
                            error_str = str(e)

                            auth_error = _youtube_auth_error(error_str)
                            if auth_error:
                                raise YouTubeDownloadError(auth_error) from None

                            # Retry on transient 403 errors
                            if _is_forbidden_error(error_str) and attempt < max_retries - 1:
                                delay = 2.0 + attempt * 2.0  # Increasing delay: 2s, 4s, 6s
                                logger.warning(
                                    f"YouTube download got 403 error, retrying in {delay}s ({attempt + 1}/{max_retries})..."
                                )
                                _report_download_retry(
                                    on_progress,
                                    attempt=attempt + 1,
                                    max_attempts=max_retries,
                                    delay_seconds=delay,
                                )
                                time.sleep(delay)
                                continue

                            # YouTube may refuse the only open track. The protected
                            # ones, which were left alone so far, can still work.
                            if not decoded_everything and _has_no_usable_format(error_str):
                                logger.info("YouTube listed no usable open audio; decoding the protected tracks")
                                continue

                            # Try broader selectors when format is not available.
                            if _is_format_unavailable_error(error_str):
                                logger.warning(
                                    f"YouTube format selector unavailable ({format_selector}); trying fallback selector."
                                )
                                break

                            # For other errors, abort immediately.
                            raise

                # If we exhausted all retries
                if last_error:
                    raise last_error
            except BaseException:
                shutil.rmtree(library_out_dir, ignore_errors=True)
                raise
            finally:
                if cancel_event.is_set():
                    shutil.rmtree(library_out_dir, ignore_errors=True)

        # Run in thread to not block event loop
        loop = asyncio.get_running_loop()
        download_future = loop.run_in_executor(None, _run_download)
        try:
            await asyncio.shield(download_future)
        except asyncio.CancelledError:
            cancel_event.set()
            try:
                await asyncio.wait_for(asyncio.shield(download_future), timeout=2.0)
            except Exception as exc:
                logger.debug("YouTube download cancellation drain failed: {}", type(exc).__name__)
            raise

        try:
            if final_path and final_path.exists():
                return await _ensure_audio_only_file(final_path)

            # Try to find the file (audio formats only)
            for ext in ["webm", "m4a", "opus", "mp3", "wav", "ogg", "flac", "aac"]:
                for f in library_out_dir.glob(f"*.{ext}"):
                    return await _ensure_audio_only_file(f)

            raise YouTubeDownloadError("Downloaded file not found")
        except BaseException:
            shutil.rmtree(library_out_dir, ignore_errors=True)
            raise

    except ImportError as exc:
        if getattr(sys, "frozen", False):
            raise YouTubeDownloadError("The frozen yt-dlp runtime is unavailable or incomplete") from exc
        logger.warning("yt-dlp library not available, falling back to subprocess")

    # Source/dev-only fallback if the library import fails. Frozen builds ship
    # the exact pinned package inside PyInstaller and must never execute a
    # distlib/PATH launcher whose shebang points at a build-machine Python.
    if youtube_session.status()["connected"]:
        raise YouTubeDownloadError("The yt-dlp library is required to use the imported YouTube sign-in.")
    exe = find_media_tool("yt-dlp")
    exe_cmd = [sys.executable, "-m", "yt_dlp"] if not exe else [exe]

    # Retry logic for 403 errors and format selector fallbacks
    max_retries = 3
    last_error_msg = ""
    stdout = ""
    stderr = ""
    proc = None

    for format_selector in _FORMAT_SELECTORS:
        args = [
            *exe_cmd,
            "--no-config",
            "--no-plugin-dirs",
            "--no-remote-components",
            "--use-extractors",
            "youtube.*",
            "--no-js-runtimes",
            "--no-playlist",
            "-f",
            format_selector,
            "-o",
            template,
            "--print",
            "after_move:filepath",
            "--no-progress",
            "--concurrent-fragments",
            str(_CONCURRENT_FRAGMENT_DOWNLOADS),
            url,
        ]
        if quickjs_path:
            args[-1:-1] = ["--js-runtimes", f"quickjs:{quickjs_path}"]

        for attempt in range(max_retries):
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **hidden_subprocess_kwargs(),
            )
            stdout_b, stderr_b = await communicate_or_kill_on_cancel(
                proc,
                max_stdout_bytes=1024 * 1024,
                max_stderr_bytes=1024 * 1024,
            )
            stdout = (stdout_b or b"").decode("utf-8", errors="replace")
            stderr = (stderr_b or b"").decode("utf-8", errors="replace")

            if proc.returncode == 0:
                break

            last_error_msg = stderr.strip() or stdout.strip() or f"yt-dlp exited with code {proc.returncode}"

            auth_error = _youtube_auth_error(last_error_msg)
            if auth_error:
                raise YouTubeDownloadError(auth_error)

            if _is_forbidden_error(last_error_msg) and attempt < max_retries - 1:
                delay = 2.0 + attempt * 2.0  # Increasing delay: 2s, 4s, 6s
                logger.warning(f"YouTube download got 403 error, retrying in {delay}s ({attempt + 1}/{max_retries})...")
                _report_download_retry(
                    on_progress,
                    attempt=attempt + 1,
                    max_attempts=max_retries,
                    delay_seconds=delay,
                )
                await asyncio.sleep(delay)
                continue

            if _is_format_unavailable_error(last_error_msg):
                logger.warning(f"YouTube format selector unavailable ({format_selector}); trying fallback selector.")
                break

            raise YouTubeDownloadError(last_error_msg)

        if proc and proc.returncode == 0:
            break
    else:
        raise YouTubeDownloadError(last_error_msg or "yt-dlp failed to download audio")

    lines = [ln.strip().strip('"') for ln in stdout.splitlines() if ln.strip()]
    if not lines:
        raise YouTubeDownloadError("yt-dlp did not report an output file path.")

    path = Path(lines[-1])
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.exists():
        raise YouTubeDownloadError(f"Downloaded file not found: {path}")
    return await _ensure_audio_only_file(path)
