"""YouTube search, channel and video lookup, thumbnail proxy, and transcription routes.

Third domain lifted out of ``web_api.create_app``, following the shape of
:mod:`src.api.runtime_routes`.

The thumbnail proxy carries the interesting constraints: it only ever fetches
from YouTube's image hosts over HTTPS, re-validates every redirect target
against that same allowlist rather than letting aiohttp follow them, and caps
the body it will buffer. Those rules and the helpers enforcing them moved here
with the handler, since nothing else used them.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urljoin, urlparse

from aiohttp import ClientSession, ClientTimeout, web
from loguru import logger

from src.api.app_keys import APP_HTTP_SESSION
from src.api.youtube_browser_session import (
    APP_BROWSER_SESSION,
    BrowserSessionHandoff,
    accept_browser_session,
    browser_connect_cancel,
    browser_connect_start,
    browser_connect_status,
)
from src.config import Config
from src.core.provider_errors import OnnxModelMissing
from src.youtube_api import (
    UNSUPPORTED_YOUTUBE_URL_MESSAGE,
    YouTubeApiError,
    extract_youtube_video_id,
    get_video_by_id,
    get_youtube_channel,
    is_youtube_url_like,
    parse_youtube_channel_source,
    search_youtube_channels,
    search_youtube_videos,
)
from src.youtube_login import YouTubeLogin
from src.youtube_session import MAX_COOKIE_BYTES, youtube_session

APP_YOUTUBE_LOGIN = web.AppKey("youtube_login", YouTubeLogin)

# Video stills, then channel avatars.
THUMBNAIL_ALLOWED_HOSTS = {"i.ytimg.com", "img.youtube.com", "yt3.ggpht.com", "yt3.googleusercontent.com"}
THUMBNAIL_MAX_BYTES = 2 * 1024 * 1024
_MISSING_API_KEY_MESSAGE = "Missing YouTube API key. Set YOUTUBE_API_KEY or save it in Settings."
_CHANNEL_BODY_BYTES = 8192
_CHANNEL_LOOKUP_SECONDS = 12
_CHANNEL_QUERY_CHARACTERS = 100


class PublicRecordPort(Protocol):
    """A transcript record as the REST layer serialises it."""

    def to_public(self, *, include_content: bool) -> dict[str, Any]: ...


class YoutubeControllerPort(Protocol):
    """Only the scheduling seam consumed by YouTube routes."""

    async def start_youtube_transcription(self, payload: dict[str, Any]) -> PublicRecordPort: ...


@dataclass(frozen=True)
class YoutubeRoutesService:
    """Dependencies the YouTube domain needs from the surrounding app."""

    controller: YoutubeControllerPort


APP_YOUTUBE_SERVICE: web.AppKey[YoutubeRoutesService] = web.AppKey(
    "youtube_routes_service",
    YoutubeRoutesService,
)


def safe_thumbnail_url(raw_url: str) -> str | None:
    """Return the URL only if it points at an allowlisted YouTube CDN host."""
    value = (raw_url or "").strip()
    if not value:
        return None
    parsed = urlparse(value)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https":
        return None
    if parsed.username or parsed.password:
        return None
    if host not in THUMBNAIL_ALLOWED_HOSTS:
        return None
    try:
        if parsed.port not in (None, 443):
            return None
    except ValueError:
        return None
    return parsed.geturl()


async def read_limited_response_body(content: Any, max_bytes: int) -> bytes:
    body = bytearray()
    total = 0
    chunk_size = 64 * 1024

    while True:
        remaining = max_bytes + 1 - total
        if remaining <= 0:
            raise ValueError("response too large")

        chunk = await content.read(min(chunk_size, remaining))
        if not chunk:
            break

        body.extend(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("response too large")

    return bytes(body)


def _configured_api_key() -> str:
    return (getattr(Config, "YOUTUBE_API_KEY", "") or "").strip()


def _http_session(request: web.Request) -> ClientSession | None:
    return request.app.get(APP_HTTP_SESSION)


def _api_error(error: YouTubeApiError) -> web.Response:
    return web.json_response(
        {"message": str(error), "code": error.code}, status=error.status, headers={"Cache-Control": "no-store"}
    )


async def _channel_field(request: web.Request, field: str) -> object:
    """Read the only accepted field of a small JSON body, or None when the body is unusable."""
    try:
        if request.content_type != "application/json" or (request.content_length or 0) > _CHANNEL_BODY_BYTES:
            return None
        payload = json.loads(await read_limited_response_body(request.content, _CHANNEL_BODY_BYTES))
    except ValueError, RecursionError:
        return None
    return payload[field] if isinstance(payload, dict) and payload.keys() == {field} else None


def _channel_input_error(message: str) -> web.Response:
    return _api_error(YouTubeApiError(message, status=400, code="youtube_channel_invalid"))


async def channel(request: web.Request) -> web.Response:
    """Resolve a channel on demand without retaining a subscription or using login cookies."""
    selector = parse_youtube_channel_source(await _channel_field(request, "source"))
    if selector is None:
        return _channel_input_error("Enter a YouTube @handle, channel ID or HTTPS channel link.")
    return await _channel_lookup(
        request,
        lambda api_key, session: get_youtube_channel(
            api_key, selector, session=session, timeout=ClientTimeout(total=6)
        ),
    )


async def channel_search(request: web.Request) -> web.Response:
    """Find channels by name. The text stays out of the URL, like every other channel identity."""
    raw = await _channel_field(request, "query")
    query = " ".join(raw.split()) if isinstance(raw, str) else ""
    if not 0 < len(query) <= _CHANNEL_QUERY_CHARACTERS:
        return _channel_input_error("Enter the name of a YouTube channel.")

    async def find(api_key: str, session: ClientSession) -> dict[str, Any]:
        return {"items": await search_youtube_channels(api_key, query, session=session, timeout=ClientTimeout(total=6))}

    return await _channel_lookup(request, find)


async def _channel_lookup(
    request: web.Request, read: Callable[[str, ClientSession], Awaitable[dict[str, Any]]]
) -> web.Response:
    api_key = _configured_api_key()
    if not api_key:
        return _api_error(YouTubeApiError(_MISSING_API_KEY_MESSAGE, status=400, code="youtube_api_key_missing"))
    session = _http_session(request)
    if session is None:
        return _api_error(YouTubeApiError("The YouTube service is not ready. Please try again.", status=503))

    try:
        async with asyncio.timeout(_CHANNEL_LOOKUP_SECONDS):
            result = await read(api_key, session)
    except YouTubeApiError as exc:
        if exc.code == "youtube_offline":
            return _api_error(
                YouTubeApiError("Could not reach YouTube. Check your internet connection and try again.", code=exc.code)
            )
        return _api_error(exc)
    except TimeoutError:
        return _api_error(YouTubeApiError("YouTube API request timed out", status=504, code="youtube_timeout"))
    except Exception:
        logger.warning("YouTube channel lookup failed")
        return _api_error(YouTubeApiError("Could not load the YouTube channel. Please try again.", status=500))
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def search(request: web.Request) -> web.Response:
    q = (request.query.get("q") or "").strip()
    if not q:
        return web.json_response({"message": "Missing query parameter: q"}, status=400)
    if len(q) > 500:
        return web.json_response({"message": "Search query is too long"}, status=400)

    api_key = _configured_api_key()
    if not api_key:
        return web.json_response({"message": _MISSING_API_KEY_MESSAGE}, status=400)

    raw_max = (request.query.get("maxResults") or "").strip()
    try:
        max_results = int(raw_max) if raw_max else 10
    except Exception:
        max_results = 10

    page_token = (request.query.get("pageToken") or "").strip() or None
    if page_token and len(page_token) > 512:
        return web.json_response({"message": "Page token is too long"}, status=400)

    session = _http_session(request)
    if not session:
        return web.json_response({"message": "HTTP session not initialized"}, status=500)

    direct_video_id = extract_youtube_video_id(q)
    if direct_video_id:
        try:
            video = await get_video_by_id(
                api_key,
                direct_video_id,
                session=session,
                timeout=ClientTimeout(total=30),
            )
        except ValueError as exc:
            return web.json_response({"message": str(exc)}, status=400)
        except YouTubeApiError as exc:
            return _api_error(exc)
        except Exception:
            logger.warning("YouTube direct URL lookup failed")
            return web.json_response({"message": "YouTube video fetch failed"}, status=500)

        if not video:
            return web.json_response({"message": "Video not found", "code": "youtube_video_not_found"}, status=404)

        return web.json_response(
            {
                "query": q,
                "nextPageToken": "",
                "prevPageToken": "",
                "totalResults": 1 if video else 0,
                "resultsPerPage": 1 if video else 0,
                "items": [video] if video else [],
            }
        )

    if is_youtube_url_like(q):
        logger.warning("Unsupported YouTube URL format sent to search endpoint")
        return web.json_response(
            {"message": UNSUPPORTED_YOUTUBE_URL_MESSAGE, "code": "unsupported_youtube_url"},
            status=400,
        )

    try:
        payload = await search_youtube_videos(
            api_key,
            q,
            max_results=max_results,
            page_token=page_token,
            session=session,
        )
    except ValueError as exc:
        return web.json_response({"message": str(exc)}, status=400)
    except YouTubeApiError as exc:
        return _api_error(exc)
    except Exception:
        logger.warning("YouTube search failed")
        return web.json_response({"message": "YouTube search failed"}, status=500)

    return web.json_response(payload)


async def video(request: web.Request) -> web.Response:
    """Fetch video details by video ID or URL."""
    video_id = (request.query.get("id") or "").strip()
    url_param = (request.query.get("url") or "").strip()

    selected = extract_youtube_video_id(url_param) if url_param else None
    if (
        len(request.query.getall("id", [])) > 1
        or len(request.query.getall("url", [])) > 1
        or (url_param and (not selected or (video_id and video_id != selected)))
    ):
        return web.json_response(
            {"message": UNSUPPORTED_YOUTUBE_URL_MESSAGE, "code": "unsupported_youtube_url"},
            status=400,
        )
    video_id = selected or video_id

    if not video_id:
        return web.json_response({"message": "Missing video ID or URL parameter"}, status=400)

    api_key = _configured_api_key()
    if not api_key:
        return web.json_response({"message": _MISSING_API_KEY_MESSAGE}, status=400)

    session = _http_session(request)
    if not session:
        return web.json_response({"message": "HTTP session not initialized"}, status=500)

    try:
        found = await get_video_by_id(
            api_key,
            video_id,
            session=session,
            timeout=ClientTimeout(total=30),
        )
    except ValueError as exc:
        return web.json_response({"message": str(exc)}, status=400)
    except YouTubeApiError as exc:
        return _api_error(exc)
    except Exception:
        logger.warning("YouTube video fetch failed")
        return web.json_response({"message": "YouTube video fetch failed"}, status=500)

    if not found:
        return web.json_response({"message": "Video not found"}, status=404)

    return web.json_response(found)


async def thumbnail(request: web.Request) -> web.Response:
    url = safe_thumbnail_url(request.query.get("url") or "")
    if not url:
        return web.json_response({"message": "Invalid YouTube thumbnail URL"}, status=400)

    session = _http_session(request)
    if not session:
        return web.json_response({"message": "HTTP session not initialized"}, status=500)

    try:
        current_url = url
        body: bytes | None = None
        content_type = ""
        for _redirect_count in range(4):
            async with session.get(
                current_url,
                timeout=ClientTimeout(total=10),
                allow_redirects=False,
            ) as resp:
                if 300 <= resp.status < 400:
                    location = (resp.headers.get("Location") or "").strip()
                    redirected_url = safe_thumbnail_url(urljoin(current_url, location))
                    if not location or not redirected_url:
                        return web.json_response(
                            {"message": "Unsafe thumbnail redirect"},
                            status=502,
                        )
                    current_url = redirected_url
                    continue
                if resp.status >= 400:
                    return web.json_response({"message": "Thumbnail fetch failed"}, status=resp.status)
                content_type = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if not content_type.startswith("image/"):
                    return web.json_response({"message": "Thumbnail response is not an image"}, status=415)
                try:
                    content_length = int(resp.headers.get("Content-Length") or 0)
                except TypeError, ValueError:
                    content_length = 0
                if content_length > THUMBNAIL_MAX_BYTES:
                    return web.json_response({"message": "Thumbnail response is too large"}, status=413)
                try:
                    body = await read_limited_response_body(resp.content, THUMBNAIL_MAX_BYTES)
                except ValueError:
                    return web.json_response({"message": "Thumbnail response is too large"}, status=413)
                break
        if body is None:
            return web.json_response({"message": "Too many thumbnail redirects"}, status=502)
    except TimeoutError:
        return web.json_response({"message": "Thumbnail fetch timed out"}, status=504)
    except Exception:
        logger.exception("YouTube thumbnail proxy failed")
        return web.json_response({"message": "Thumbnail fetch failed"}, status=502)

    return web.Response(
        body=body,
        content_type=content_type or "image/jpeg",
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def transcribe(request: web.Request) -> web.Response:
    from src.api.import_duplicates import check_requested, check_unavailable, duplicate_response
    from src.data.import_identity import DuplicateCheckUnavailable, DuplicateImport

    controller = request.app[APP_YOUTUBE_SERVICE].controller
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"message": "Invalid JSON"}, status=400)

    try:
        command = payload if isinstance(payload, dict) else {}
        # Only the query selects the policy. Never let a JSON field silently override it.
        command.pop("duplicates", None)
        if check_requested(request):
            command["duplicates"] = "check"
        rec = await controller.start_youtube_transcription(command)
    except DuplicateImport as exc:
        return duplicate_response(exc)
    except DuplicateCheckUnavailable:
        return check_unavailable()
    except OnnxModelMissing:
        return web.json_response({"code": OnnxModelMissing.code, "message": OnnxModelMissing.message}, status=400)
    except ValueError as exc:
        return web.json_response({"message": str(exc)}, status=400)
    except Exception as exc:
        logger.error("Failed to start YouTube transcription (error_type={})", type(exc).__name__)
        return web.json_response({"message": "Failed to start YouTube transcription"}, status=500)

    return web.json_response(rec.to_public(include_content=True))


async def session_status(request: web.Request) -> web.Response:
    return web.json_response(youtube_session.status(), headers={"Cache-Control": "no-store"})


async def session_connect(request: web.Request) -> web.Response:
    try:
        body = await read_limited_response_body(request.content, 2 * MAX_COOKIE_BYTES)
        payload = json.loads(body)
        if not isinstance(payload, dict) or not isinstance(payload.get("cookies"), str):
            raise ValueError
        await request.app[APP_YOUTUBE_LOGIN].cancel()
        youtube_session.connect(payload["cookies"])
        request.app[APP_BROWSER_SESSION].clear()
    except ValueError:
        return web.json_response(
            {"message": "The YouTube sign-in file is invalid or contains no usable YouTube session."},
            status=400,
            headers={"Cache-Control": "no-store"},
        )
    return web.json_response(youtube_session.status(), headers={"Cache-Control": "no-store"})


async def session_disconnect(request: web.Request) -> web.Response:
    await request.app[APP_YOUTUBE_LOGIN].cancel()
    request.app[APP_BROWSER_SESSION].clear()
    youtube_session.disconnect()
    return web.json_response(youtube_session.status(), headers={"Cache-Control": "no-store"})


async def login_status(request: web.Request) -> web.Response:
    return web.json_response(request.app[APP_YOUTUBE_LOGIN].status(), headers={"Cache-Control": "no-store"})


async def login_start(request: web.Request) -> web.Response:
    return web.json_response(await request.app[APP_YOUTUBE_LOGIN].start(), headers={"Cache-Control": "no-store"})


async def login_cancel(request: web.Request) -> web.Response:
    await request.app[APP_YOUTUBE_LOGIN].cancel()
    return await login_status(request)


async def cleanup_login(app: web.Application) -> None:
    await app[APP_YOUTUBE_LOGIN].close()


def register_youtube_routes(app: web.Application, *, controller: YoutubeControllerPort) -> None:
    """Register the YouTube domain without web_api closure coupling."""

    app[APP_YOUTUBE_SERVICE] = YoutubeRoutesService(controller=controller)
    app[APP_BROWSER_SESSION] = BrowserSessionHandoff()
    app[APP_YOUTUBE_LOGIN] = YouTubeLogin(youtube_session)
    app.on_cleanup.append(cleanup_login)
    app.router.add_get("/api/youtube/session/login", login_status)
    app.router.add_post("/api/youtube/session/login", login_start)
    app.router.add_delete("/api/youtube/session/login", login_cancel)
    app.router.add_get("/api/youtube/session/browser-connect", browser_connect_status)
    app.router.add_post("/api/youtube/session/browser-connect", browser_connect_start)
    app.router.add_delete("/api/youtube/session/browser-connect", browser_connect_cancel)
    app.router.add_post("/api/youtube/session/browser-accept", accept_browser_session)

    app.router.add_get("/api/youtube/search", search)
    app.router.add_post("/api/youtube/channel", channel)
    app.router.add_post("/api/youtube/channel/search", channel_search)
    app.router.add_get("/api/youtube/video", video)
    app.router.add_get("/api/youtube/thumbnail", thumbnail)
    app.router.add_post("/api/youtube/transcribe", transcribe)
    app.router.add_get("/api/youtube/session", session_status)
    app.router.add_post("/api/youtube/session", session_connect)
    app.router.add_delete("/api/youtube/session", session_disconnect)
