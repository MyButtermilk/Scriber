from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import ParseResult, parse_qs, urlparse

from aiohttp import ClientError, ClientSession, ClientTimeout

YOUTUBE_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
UNSUPPORTED_YOUTUBE_URL_MESSAGE = (
    "Unsupported YouTube URL format. Paste a YouTube watch, live, shorts, embed, or youtu.be link."
)
_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")
_YOUTUBE_HOST_SUFFIXES = ("youtube.com", "youtube-nocookie.com")
_YOUTU_BE_HOSTS = {"youtu.be", "www.youtu.be"}
_MAX_YOUTUBE_API_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_PUBLIC_COUNT = (1 << 63) - 1


class YouTubeApiError(RuntimeError):
    def __init__(self, message: str, *, status: int = 500, details: Any | None = None):
        super().__init__(message)
        self.status = int(status)
        self.details = details


_DURATION_RE = re.compile(r"^PT(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?$")


def parse_iso8601_duration(value: str) -> int:
    match = _DURATION_RE.match((value or "").strip().upper())
    if not match:
        return 0
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return hours * 3600 + minutes * 60 + seconds


def format_duration(seconds: int) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _parse_youtube_url(value: str) -> ParseResult | None:
    candidate = (value or "").strip()
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    elif "/" in candidate and "://" not in candidate:
        candidate = f"https://{candidate}"
    try:
        parsed = urlparse(candidate)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None:
            return None
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if host in _YOUTU_BE_HOSTS or any(
        host == suffix or host.endswith(f".{suffix}") for suffix in _YOUTUBE_HOST_SUFFIXES
    ):
        return parsed
    return None


def _is_valid_video_id(value: str) -> bool:
    return bool(_YOUTUBE_VIDEO_ID_RE.fullmatch((value or "").strip()))


def is_youtube_url_like(value: str) -> bool:
    return _parse_youtube_url(value) is not None


def _best_thumbnail_url(thumbnails: Any) -> str:
    if not isinstance(thumbnails, dict):
        return ""
    for key in ("maxres", "standard", "high", "medium", "default"):
        entry = thumbnails.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("url"), str) and entry["url"].strip():
            return entry["url"].strip()
    return ""


def _clamp_max_results(value: int, *, default: int = 10) -> int:
    if not isinstance(value, int):
        return default
    if value <= 0:
        return default
    return 50 if value > 50 else value


def _safe_nonnegative_count(value: Any) -> int:
    raw = str(value or "").strip()
    if not raw.isascii() or not raw.isdigit():
        return 0
    # Avoid Python's large-integer conversion limit and keep REST values within
    # the range safely represented by common database/consumer types.
    if len(raw) > 19:
        return _MAX_PUBLIC_COUNT
    return min(int(raw), _MAX_PUBLIC_COUNT)


async def _read_youtube_json_response(resp: Any) -> Any:
    content_length = getattr(resp, "content_length", None)
    if isinstance(content_length, int) and content_length > _MAX_YOUTUBE_API_RESPONSE_BYTES:
        raise YouTubeApiError("YouTube API response was too large", status=502)

    body = bytearray()
    async for chunk in resp.content.iter_chunked(64 * 1024):
        body.extend(chunk)
        if len(body) > _MAX_YOUTUBE_API_RESPONSE_BYTES:
            raise YouTubeApiError("YouTube API response was too large", status=502)
    if not body:
        return {}
    try:
        return json.loads(body.decode(resp.charset or "utf-8"))
    except (LookupError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise YouTubeApiError("Unexpected YouTube API response", status=502) from exc


async def _request_json(
    session: ClientSession,
    url: str,
    params: dict[str, str],
    *,
    timeout: ClientTimeout | None = None,
) -> dict[str, Any]:
    try:
        async with session.get(url, params=params, timeout=timeout) as resp:
            payload: Any = await _read_youtube_json_response(resp)

            if resp.status >= 400:
                message = ""
                if isinstance(payload, dict):
                    err = payload.get("error")
                    if isinstance(err, dict) and isinstance(err.get("message"), str):
                        message = err["message"].strip()
                if not message:
                    message = f"YouTube API request failed ({resp.status})"
                raise YouTubeApiError(message, status=resp.status, details=payload)

            if not isinstance(payload, dict):
                raise YouTubeApiError("Unexpected YouTube API response", status=502, details=payload)
            return payload
    except TimeoutError as exc:
        raise YouTubeApiError("YouTube API request timed out", status=504) from exc
    except ClientError as exc:
        raise YouTubeApiError("YouTube API request failed", status=502) from exc


def _video_items(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield item


def _object_field(item: dict[str, Any], key: str) -> dict[str, Any]:
    value = item.get(key)
    return value if isinstance(value, dict) else {}


def _text_field(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    return value.strip() if isinstance(value, str) else ""


def _video_preview(video_id: str, item: dict[str, Any]) -> dict[str, Any]:
    snippet = _object_field(item, "snippet")
    return {
        "videoId": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": _text_field(snippet, "title"),
        "description": _text_field(snippet, "description"),
        "channelTitle": _text_field(snippet, "channelTitle"),
        "publishedAt": _text_field(snippet, "publishedAt"),
        "thumbnailUrl": _best_thumbnail_url(snippet.get("thumbnails")),
    }


def _video_details(item: dict[str, Any]) -> dict[str, Any]:
    details = _object_field(item, "contentDetails")
    statistics = _object_field(item, "statistics")
    seconds = parse_iso8601_duration(_text_field(details, "duration"))
    return {
        "duration": format_duration(seconds),
        "durationSeconds": seconds,
        "viewCount": _safe_nonnegative_count(statistics.get("viewCount")),
        "likeCount": _safe_nonnegative_count(statistics.get("likeCount")),
    }


async def search_youtube_videos(
    api_key: str,
    query: str,
    *,
    max_results: int = 10,
    page_token: str | None = None,
    session: ClientSession,
    timeout: ClientTimeout | None = None,
) -> dict[str, Any]:
    api_key = (api_key or "").strip()
    query = (query or "").strip()
    if not api_key:
        raise ValueError("Missing API key")
    if not query:
        raise ValueError("Missing search query")
    if len(query) > 500:
        raise ValueError("Search query is too long")
    if page_token and len(page_token) > 512:
        raise ValueError("Page token is too long")

    max_results = _clamp_max_results(int(max_results) if str(max_results).strip().isdigit() else 10)

    search_params: dict[str, str] = {
        "part": "snippet",
        "type": "video",
        "q": query,
        "maxResults": str(max_results),
        "key": api_key,
        "safeSearch": "moderate",
    }
    if page_token:
        search_params["pageToken"] = page_token

    search = await _request_json(session, YOUTUBE_SEARCH_URL, search_params, timeout=timeout)
    # Keep the first result for each playable ID in the original search order.
    results: dict[str, dict[str, Any]] = {}
    for item in _video_items(search):
        video_id = _text_field(_object_field(item, "id"), "videoId")
        if not _is_valid_video_id(video_id) or video_id in results:
            continue
        results[video_id] = {
            **_video_preview(video_id, item),
            "duration": "",
            "durationSeconds": 0,
            "viewCount": 0,
            "likeCount": 0,
        }

    if results:
        videos_params: dict[str, str] = {
            "part": "contentDetails,statistics",
            "id": ",".join(results),
            "key": api_key,
        }
        videos = await _request_json(session, YOUTUBE_VIDEOS_URL, videos_params, timeout=timeout)
        for video in _video_items(videos):
            video_id = _text_field(video, "id")
            if video_id in results:
                results[video_id].update(_video_details(video))

    page_info = _object_field(search, "pageInfo")
    return {
        "query": query,
        "nextPageToken": _text_field(search, "nextPageToken"),
        "prevPageToken": _text_field(search, "prevPageToken"),
        "totalResults": _safe_nonnegative_count(page_info.get("totalResults")),
        "resultsPerPage": _safe_nonnegative_count(page_info.get("resultsPerPage")),
        "items": list(results.values()),
    }


async def get_video_by_id(
    api_key: str,
    video_id: str,
    *,
    session: ClientSession,
    timeout: ClientTimeout | None = None,
) -> dict[str, Any] | None:
    """Fetch video details by video ID. Returns None if video not found."""
    api_key = (api_key or "").strip()
    video_id = (video_id or "").strip()
    if not api_key:
        raise ValueError("Missing API key")
    if not video_id:
        raise ValueError("Missing video ID")
    if not _is_valid_video_id(video_id):
        raise ValueError("Invalid YouTube video ID")

    videos_params: dict[str, str] = {
        "part": "snippet,contentDetails,statistics",
        "id": video_id,
        "key": api_key,
    }
    videos = await _request_json(session, YOUTUBE_VIDEOS_URL, videos_params, timeout=timeout)
    for video in _video_items(videos):
        if _text_field(video, "id") == video_id:
            return {**_video_preview(video_id, video), **_video_details(video)}
    return None


def extract_youtube_video_id(url: str) -> str | None:
    """Extract video ID from various YouTube URL formats."""
    parsed = _parse_youtube_url(url)
    if not parsed:
        return None

    host = (parsed.hostname or "").lower().rstrip(".")
    path_parts = [part for part in parsed.path.split("/") if part]
    # A path-based link selects the video itself. Never guess from a nested
    # URL, an unrelated query parameter or an 11-character prefix.
    if host in _YOUTU_BE_HOSTS:
        video_id = path_parts[0] if path_parts else ""
    elif path_parts and path_parts[0].lower() in {"embed", "v", "shorts", "live"}:
        video_id = path_parts[1] if len(path_parts) >= 2 else ""
    else:
        values = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
        video_id = values[0] if len(values) == 1 else ""
    return video_id if _YOUTUBE_VIDEO_ID_RE.fullmatch(video_id) else None
