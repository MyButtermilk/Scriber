from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Collection, Iterator
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import SplitResult, parse_qs, unquote, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout

YOUTUBE_SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
YOUTUBE_VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
YOUTUBE_CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
YOUTUBE_PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems"
UNSUPPORTED_YOUTUBE_URL_MESSAGE = (
    "Unsupported YouTube URL format. Paste a YouTube watch, live, shorts, embed, or youtu.be link."
)
_YOUTUBE_VIDEO_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{11}$")
_YOUTUBE_CHANNEL_ID_RE = re.compile(r"UC[a-zA-Z0-9_-]{22}")
_CHANNEL_HOST_RE = re.compile(r"(?:(?:www|m)\.)?youtube\.com(?::443)?", re.IGNORECASE | re.ASCII)
_CHANNEL_TABS = {"featured", "videos", "shorts", "streams", "playlists", "community", "posts", "podcasts", "about"}
_YOUTUBE_HOST_SUFFIXES = ("youtube.com", "youtube-nocookie.com")
_YOUTU_BE_HOSTS = {"youtu.be", "www.youtu.be"}
_MAX_YOUTUBE_API_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_CHANNEL_RESULTS = 10
_MAX_PUBLIC_COUNT = (1 << 63) - 1

type ChannelSelector = tuple[Literal["id", "forHandle", "forUsername"], str]


class YouTubeApiError(RuntimeError):
    """Only application-authored messages and codes may cross the HTTP boundary."""

    def __init__(self, message: str, *, status: int = 502, code: str = "youtube_api_error"):
        super().__init__(message)
        self.status = status
        self.code = code


_DURATION_RE = re.compile(r"^PT(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?$")


def parse_iso8601_duration(value: str) -> int:
    if len(value or "") > 32:
        return 0
    match = _DURATION_RE.match((value or "").strip().upper())
    if not match:
        return 0
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds") or 0)
    return hours * 3600 + minutes * 60 + seconds


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _parse_youtube_url(value: str) -> SplitResult | None:
    candidate = (value or "").strip()
    if candidate.startswith("//"):
        candidate = f"https:{candidate}"
    elif ("/" in candidate or "?" in candidate) and not re.match(r"^[a-zA-Z][\w+.-]*://", candidate):
        candidate = f"https://{candidate}"
    try:
        parsed = urlsplit(candidate)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None:
            return None
        host = (parsed.hostname or "").removesuffix(".")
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


def _channel_name(value: str) -> bool:
    # Keep international letters and combining marks intact for YouTube's lookup.
    return (
        1 <= len(value) <= 100
        and value[0].isalnum()
        and value[-1] not in "._-·"
        and all(c.isalnum() or c in "._-·" or unicodedata.category(c).startswith("M") for c in value)
    )


def parse_youtube_channel_source(source: object) -> ChannelSelector | None:
    """Extract one channels.list filter. Never fetch the submitted URL."""
    if not isinstance(source, str) or len(source) > 2048:
        return None
    value = source.strip()
    if _YOUTUBE_CHANNEL_ID_RE.fullmatch(value):
        return "id", value
    if value.startswith("@"):
        return ("forHandle", value) if _channel_name(value[1:]) else None
    if "\\" in value or any(c.isspace() or not c.isprintable() for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme != "https" or not _CHANNEL_HOST_RE.fullmatch(url.netloc):
            return None
        # Decode each segment once so an encoded slash cannot change the path.
        parts = [unquote(part, errors="strict") for part in url.path.removeprefix("/").removesuffix("/").split("/")]
    except ValueError:
        return None
    identity_segments = 1 if parts[0].startswith("@") else 2
    if len(parts) == identity_segments + 1 and parts[-1] in _CHANNEL_TABS:
        parts.pop()
    match parts:
        case [handle] if handle.startswith("@") and _channel_name(handle[1:]):
            return "forHandle", handle
        case ["channel", identifier] if _YOUTUBE_CHANNEL_ID_RE.fullmatch(identifier):
            return "id", identifier
        case ["user", username] if _channel_name(username):
            return "forUsername", username
    return None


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
    except LookupError, ValueError, RecursionError:
        # A decoder exception may retain the entire provider response.
        pass
    raise YouTubeApiError("Unexpected YouTube API response")


def _channel_not_found() -> YouTubeApiError:
    return YouTubeApiError("YouTube channel not found.", status=404, code="youtube_channel_not_found")


def _api_failure(status: int, payload: Any) -> YouTubeApiError:
    # Google can echo the key or a search term in its message and error details.
    # Only use known reason codes for classification. Never forward the body.
    error = _object_field(payload, "error") if isinstance(payload, dict) else {}
    reasons = {_text_field(error, "status")}
    for field in ("errors", "details"):
        entries = error.get(field)
        if isinstance(entries, list):
            reasons.update(_text_field(entry, "reason") for entry in entries if isinstance(entry, dict))
    if status == 429 or reasons & {
        "quotaExceeded",
        "dailyLimitExceeded",
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "RESOURCE_EXHAUSTED",
    }:
        return YouTubeApiError(
            "YouTube API quota exceeded. Try again later.", status=429, code="youtube_quota_exceeded"
        )
    if status == 401 or reasons & {"keyInvalid", "API_KEY_INVALID", "accessNotConfigured", "SERVICE_DISABLED"}:
        return YouTubeApiError(
            "Check the YouTube API key in Settings and its access to the YouTube Data API.",
            status=403,
            code="youtube_api_key_invalid",
        )
    if status == 403:
        return YouTubeApiError("YouTube denied access to this content.", status=403, code="youtube_access_denied")
    if status in {408, 504}:
        return YouTubeApiError("YouTube API request timed out", status=504, code="youtube_timeout")
    if "channelNotFound" in reasons:
        return _channel_not_found()
    return YouTubeApiError(
        "YouTube could not complete the request. Please try again later.",
        status=status if status in {400, 404} else 502,
    )


async def _request_json(
    session: ClientSession,
    url: str,
    params: dict[str, str],
    *,
    timeout: ClientTimeout | None = None,
) -> dict[str, Any]:
    try:
        async with session.get(url, params=params, timeout=timeout, allow_redirects=False) as resp:
            if resp.status == 404 and url == YOUTUBE_CHANNELS_URL:
                raise _channel_not_found()
            if resp.status not in {200, 400, 403, 404}:
                raise _api_failure(resp.status, None)
            try:
                payload = await _read_youtube_json_response(resp)
            except YouTubeApiError:
                if resp.status != 403:
                    raise
                # Even a non-JSON denial gives no evidence of a bad key.
                payload = None
            if resp.status != 200 or (isinstance(payload, dict) and "error" in payload):
                raise _api_failure(resp.status, payload)
            if not isinstance(payload, dict):
                raise YouTubeApiError("Unexpected YouTube API response")
            return payload
    except TimeoutError:
        failure = _api_failure(504, None)
    except ClientError, OSError:
        failure = YouTubeApiError("YouTube API request failed", code="youtube_offline")
    except ValueError:
        failure = YouTubeApiError("Unexpected YouTube API response")
    # Keep transport exceptions (and their request URLs) out of the error chain.
    raise failure


def _items(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                yield item


def _verify_empty_channel_page(payload: dict[str, Any]) -> None:
    """Distinguish a reported empty page from a page of unusable records.

    The public API can omit every requested private or deleted video. Accept
    an explicit empty list or a reported zero count without fetching more
    pages. A nonempty page with no identifiable rows cannot establish that
    the channel is empty and must not clear a previous successful result.
    """
    if payload.get("items") == []:
        return
    total = _object_field(payload, "pageInfo").get("totalResults")
    if "items" not in payload and type(total) is int and total == 0:
        return
    raise YouTubeApiError("Unexpected YouTube API response")


def _object_field(item: dict[str, Any], key: str) -> dict[str, Any]:
    value = item.get(key)
    return value if isinstance(value, dict) else {}


def _text_field(item: dict[str, Any], key: str) -> str:
    value = item.get(key)
    return value.strip() if isinstance(value, str) else ""


def _video_preview(video_id: str, item: dict[str, Any]) -> dict[str, Any]:
    snippet = _object_field(item, "snippet")
    channel_id = _text_field(snippet, "channelId")
    return {
        "videoId": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": _text_field(snippet, "title"),
        "description": _text_field(snippet, "description"),
        "channelTitle": _text_field(snippet, "channelTitle"),
        **({"channelId": channel_id} if _YOUTUBE_CHANNEL_ID_RE.fullmatch(channel_id) else {}),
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


def _requested_video_details(payload: dict[str, Any], requested: Collection[str]) -> dict[str, dict[str, Any] | None]:
    """Keep only requested IDs. A conflicting owner cannot be resolved by response order."""
    details: dict[str, dict[str, Any] | None] = {}
    for video in _items(payload):
        video_id = _text_field(video, "id")
        if video_id not in requested:
            continue
        if video_id not in details:
            details[video_id] = video
            continue
        previous = details[video_id]
        if previous is not None:
            owner = _text_field(_object_field(previous, "snippet"), "channelId")
            if owner != _text_field(_object_field(video, "snippet"), "channelId"):
                details[video_id] = None
    return details


def _published_channel_videos(
    payload: dict[str, Any], channel_id: str, channel_title: str, requested: dict[str, None]
) -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    videos: dict[str, tuple[datetime, dict[str, Any]]] = {}
    saw_excluded_upload = False
    for video_id, video in _requested_video_details(payload, requested).items():
        if video is None:
            continue
        snippet = _object_field(video, "snippet")
        status = _object_field(video, "status")
        owner = _text_field(snippet, "channelId")
        if owner and owner != channel_id:
            continue
        privacy = status.get("privacyStatus")
        upload = status.get("uploadStatus", "processed")
        broadcast = snippet.get("liveBroadcastContent", "none")
        # A deleted video can carry a status without a full snippet. Keep
        # usable rows on mixed pages, but never treat missing fields alone
        # as evidence that the video is private or unavailable.
        if (
            privacy in ("private", "unlisted")
            or upload in ("deleted", "failed", "rejected", "uploaded")
            or broadcast in ("live", "upcoming")
        ):
            saw_excluded_upload = True
            continue
        if not owner or privacy != "public" or upload != "processed" or broadcast != "none":
            continue
        # A playlist insertion time can be quite different from publication.
        try:
            published = datetime.fromisoformat(_text_field(snippet, "publishedAt"))
        except ValueError:
            continue
        if published.tzinfo is None:
            continue
        if published > now:
            saw_excluded_upload = True
            continue
        # Older uploads can retain a previous name after a channel is renamed.
        preview = _video_preview(video_id, video)
        preview["channelTitle"] = channel_title
        videos[video_id] = (published, {**preview, **_video_details(video)})

    if not videos and not saw_excluded_upload:
        _verify_empty_channel_page(payload)

    # Keep the uploads order for ties even if videos.list reorders its response.
    matching = (videos[video_id] for video_id in requested if video_id in videos)
    ordered = sorted(matching, key=lambda row: row[0], reverse=True)
    return [item for _, item in ordered[:25]]


async def get_youtube_channel(
    api_key: str,
    selector: ChannelSelector,
    *,
    session: ClientSession,
    timeout: ClientTimeout,
) -> dict[str, Any]:
    """Resolve a public channel and fetch details for one page of uploads."""
    selector_name, value = selector
    channels = await _request_json(
        session,
        YOUTUBE_CHANNELS_URL,
        {"part": "snippet,contentDetails", selector_name: value, "key": api_key},
        timeout=timeout,
    )
    candidates = _items(channels)
    channel = next(candidates, None)
    if channel is None:
        _verify_empty_channel_page(channels)
        raise _channel_not_found()
    if next(candidates, None) is not None:
        # Each supported selector identifies exactly one channel. Never
        # choose between conflicting results by their position.
        raise YouTubeApiError("Unexpected YouTube API response")
    channel_id = _text_field(channel, "id")
    title = _text_field(_object_field(channel, "snippet"), "title")
    playlists = _object_field(_object_field(channel, "contentDetails"), "relatedPlaylists")
    uploads = _text_field(playlists, "uploads")
    if (
        not _YOUTUBE_CHANNEL_ID_RE.fullmatch(channel_id)
        or (selector_name == "id" and channel_id != value)
        or not title
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", uploads)
    ):
        raise YouTubeApiError("Unexpected YouTube API response")

    playlist = await _request_json(
        session,
        YOUTUBE_PLAYLIST_ITEMS_URL,
        {"part": "contentDetails", "playlistId": uploads, "maxResults": "50", "key": api_key},
        timeout=timeout,
    )
    video_ids: dict[str, None] = {}
    for item in _items(playlist):
        video_id = _text_field(_object_field(item, "contentDetails"), "videoId")
        if _is_valid_video_id(video_id):
            video_ids[video_id] = None
            if len(video_ids) == 50:
                break

    items = []
    if video_ids:
        videos = await _request_json(
            session,
            YOUTUBE_VIDEOS_URL,
            {"part": "snippet,contentDetails,statistics,status", "id": ",".join(video_ids), "key": api_key},
            timeout=timeout,
        )
        items = _published_channel_videos(videos, channel_id, title, video_ids)
    else:
        _verify_empty_channel_page(playlist)
    return {
        "channelId": channel_id,
        "title": title,
        "url": f"https://www.youtube.com/channel/{channel_id}",
        "items": items,
    }


def _update_search_preview(preview: dict[str, Any], video: dict[str, Any]) -> None:
    preview.update(_video_details(video))
    snippet = _object_field(video, "snippet")
    # Prefer the video's current title to the search index's escaped or
    # stale text. Literal entities in titles must remain literal.
    if title := _text_field(snippet, "title"):
        preview["title"] = title
    owner = _text_field(snippet, "channelId")
    if _YOUTUBE_CHANNEL_ID_RE.fullmatch(owner):
        label = _text_field(snippet, "channelTitle")
        if label or owner != preview.get("channelId"):
            preview["channelTitle"] = label
        preview["channelId"] = owner


def _avatar_url(snippet: dict[str, Any]) -> str:
    """Prefer the 88 px avatar. The result list never shows a larger one."""
    thumbnails = _object_field(snippet, "thumbnails")
    for size in ("default", "medium", "high"):
        if url := _text_field(_object_field(thumbnails, size), "url"):
            return url
    return ""


def _channel_preview(channel_id: str, item: dict[str, Any]) -> dict[str, Any] | None:
    snippet = _object_field(item, "snippet")
    title = _text_field(snippet, "title")
    if not title:
        return None
    handle = _text_field(snippet, "customUrl")
    statistics = _object_field(item, "statistics")
    # A hidden count is unknown, not zero.
    subscribers = None if statistics.get("hiddenSubscriberCount") else statistics.get("subscriberCount")
    return {
        "channelId": channel_id,
        "title": title,
        "handle": handle if handle.startswith("@") and _channel_name(handle[1:]) else "",
        "description": " ".join(_text_field(snippet, "description").split())[:240],
        "thumbnailUrl": _avatar_url(snippet),
        "subscriberCount": None if subscribers is None else _safe_nonnegative_count(subscribers),
        "videoCount": _safe_nonnegative_count(statistics.get("videoCount")),
    }


async def search_youtube_channels(
    api_key: str,
    query: str,
    *,
    session: ClientSession,
    timeout: ClientTimeout,
) -> list[dict[str, Any]]:
    """Find public channels by name, in YouTube's order of relevance.

    A search costs 100 quota units, so there is one page and no pagination.
    The second request costs one unit. It supplies the handle and subscriber
    count that tell channels with the same name apart.
    """
    found = await _request_json(
        session,
        YOUTUBE_SEARCH_URL,
        {
            "part": "snippet",
            "type": "channel",
            "q": query,
            "maxResults": str(MAX_CHANNEL_RESULTS),
            "safeSearch": "moderate",
            "key": api_key,
        },
        timeout=timeout,
    )
    ids: dict[str, None] = {}
    for item in _items(found):
        channel_id = _text_field(_object_field(item, "id"), "channelId")
        if _YOUTUBE_CHANNEL_ID_RE.fullmatch(channel_id):
            ids[channel_id] = None
        if len(ids) == MAX_CHANNEL_RESULTS:
            break
    if not ids:
        _verify_empty_channel_page(found)
        return []

    details = await _request_json(
        session,
        YOUTUBE_CHANNELS_URL,
        {"part": "snippet,statistics", "id": ",".join(ids), "maxResults": str(MAX_CHANNEL_RESULTS), "key": api_key},
        timeout=timeout,
    )
    channels: dict[str, dict[str, Any]] = {}
    for item in _items(details):
        channel_id = _text_field(item, "id")
        if channel_id in ids and (preview := _channel_preview(channel_id, item)):
            channels[channel_id] = preview
    if not channels:
        _verify_empty_channel_page(details)
    return [channels[channel_id] for channel_id in ids if channel_id in channels]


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
    for item in _items(search):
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
        if len(results) >= max_results:
            break

    if results:
        videos_params: dict[str, str] = {
            "part": "snippet,contentDetails,statistics",
            "fields": "items(id,snippet(title,channelId,channelTitle),contentDetails(duration),statistics(viewCount,likeCount))",
            "id": ",".join(results),
            "key": api_key,
        }
        videos = await _request_json(session, YOUTUBE_VIDEOS_URL, videos_params, timeout=timeout)
        for video_id, detail in _requested_video_details(videos, results).items():
            if detail is None:
                # The video link is still usable, but do not offer a
                # subscription based on contradictory channel IDs.
                results[video_id].pop("channelId", None)
                results[video_id]["channelTitle"] = ""
            else:
                _update_search_preview(results[video_id], detail)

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
    details = _requested_video_details(videos, {video_id})
    if not details:
        return None
    video = details[video_id]
    if video is None:
        raise YouTubeApiError("Unexpected YouTube API response")
    return {**_video_preview(video_id, video), **_video_details(video)}


def _youtube_video_token(url: str) -> str:
    """Keep the same URL grammar as youtube-source.ts, including for old jobs."""
    candidate = (url or "").strip()
    if "\\" in candidate or any(c.isspace() or not c.isprintable() for c in candidate):
        return ""
    parsed = _parse_youtube_url(candidate)
    if not parsed or not re.fullmatch(r"[\w.-]+(?::\d+)?", parsed.netloc, re.ASCII):
        return ""
    try:
        if parsed.port not in (None, 443 if parsed.scheme == "https" else 80):
            return ""
    except ValueError:
        return ""
    # yt-dlp can select another video from a hash route or a semicolon
    # delimiter. A timestamp like #t=90 does not change the selected video.
    if re.search(r"#!?/", candidate) or re.search(r"(?:^!?|[?&#;])v=", parsed.fragment):
        return ""

    host = (parsed.hostname or "").removesuffix(".")
    path = parsed.path.removesuffix("/")
    if host in _YOUTU_BE_HOSTS:
        return path.removeprefix("/")
    # A video path takes precedence over unrelated sharing parameters.
    match = re.fullmatch(r"/(?:embed|v|shorts|live)/([\w-]+)", path, re.IGNORECASE | re.ASCII)
    if match:
        token = match[1]
        return "" if token in {"videoseries", "live_stream"} else token
    if path not in {"", "/watch"} or ";v=" in parsed.query:
        return ""
    values = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
    return values[0] if len(values) == 1 else ""


def is_youtube_transcription_url(url: str) -> bool:
    """Allow a single short legacy token without treating it as a durable identity."""
    token = _youtube_video_token(url)
    if _YOUTUBE_VIDEO_ID_RE.fullmatch(token):
        return True
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,10}", token):
        return False
    parsed = _parse_youtube_url(url)
    if not parsed or parsed.fragment:
        return False
    if (parsed.hostname or "").removesuffix(".") in _YOUTU_BE_HOSTS:
        return not parsed.query
    return parsed.path == "/watch" and parsed.query == f"v={token}"


def extract_youtube_video_id(url: str) -> str | None:
    """Extract only a complete, unambiguous video ID."""
    token = _youtube_video_token(url)
    return token if _YOUTUBE_VIDEO_ID_RE.fullmatch(token) else None
