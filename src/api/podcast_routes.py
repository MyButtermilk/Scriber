"""Strict HTTP mapping for the controller-free Podcast domain."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from hashlib import sha256
from typing import Any, Protocol
from uuid import uuid4

from aiohttp import ClientConnectorCertificateError, ClientResponse, web
from loguru import logger

from src.core.logging_setup import emit_event
from src.podcasts.feeds import PodcastError
from src.podcasts.rules import PodcastRules
from src.podcasts.store import MAX_SEEN_BATCH


class PodcastServicePort(Protocol):
    """Podcast operations and owned lifecycle consumed by this HTTP domain."""

    def start(self) -> None: ...

    async def close(self) -> None: ...

    async def library(self) -> dict[str, Any]: ...

    async def search(self, query: str) -> list[dict[str, str]]: ...

    async def subscribe(self, feed_url: str, *, auto_process: bool = True) -> str: ...

    async def set_subscription(self, identifier: str, *, auto_process: bool) -> bool: ...

    async def preview_rules(self, identifier: str, rules: PodcastRules) -> list[dict[str, Any]] | None: ...

    async def set_rules(self, identifier: str, rules: PodcastRules) -> bool: ...

    async def unsubscribe(self, identifier: str) -> bool: ...

    async def episodes(self, identifier: str, *, offset: int = 0, unread_only: bool = False) -> dict[str, Any]: ...

    async def search_episodes(
        self, identifier: str | None, *, query: str, episode_filter: str, offset: int
    ) -> dict[str, Any]: ...

    async def mark_seen(self, identifiers: list[str]) -> int: ...

    async def set_episode_progress(
        self, identifier: str, *, read: bool | None = None, played: bool | None = None
    ) -> bool: ...

    async def mark_subscription_read(self, identifier: str) -> int: ...

    async def mark_transcript_read(self, transcript_id: str) -> bool: ...

    async def queue(self, identifier: str) -> bool: ...

    async def episode_for_transcript(self, transcript_id: str) -> dict[str, Any] | None: ...

    async def request_refresh(self) -> None: ...

    async def open_audio(self, identifier: str, *, range_header: str | None = None) -> ClientResponse | None: ...

    async def remove_download(self, identifier: str) -> bool: ...

    async def artwork(self, identifier: str) -> tuple[bytes, str] | None: ...


APP_PODCASTS: web.AppKey[PodcastServicePort] = web.AppKey("podcasts", PodcastServicePort)
_LAZY_PODCASTS: web.AppKey[Callable[[bool], PodcastServicePort]] = web.AppKey("lazy_podcasts")
_ID = re.compile(r"^[0-9a-f]{32}$")


def _service(request: web.Request, *, start: bool = True) -> PodcastServicePort:
    running = request.app.get(APP_PODCASTS)
    if running is not None:
        return running
    return request.app[_LAZY_PODCASTS](start)


def _id(request: web.Request) -> str:
    value = request.match_info["id"]
    if not _ID.fullmatch(value):
        raise web.HTTPNotFound()
    return value


async def _body(request: web.Request, keys: set[str]) -> dict[str, Any]:
    if request.content_type != "application/json" or (request.content_length or 0) > 8192:
        raise PodcastError("Expected a small JSON request.")
    content = bytearray()
    async for chunk in request.content.iter_chunked(8193):
        content.extend(chunk)
        if len(content) > 8192:
            raise PodcastError("The podcast request is too large.")
    try:
        value = json.loads(content)
    except (ValueError, UnicodeError) as exc:
        raise PodcastError("Expected a valid JSON request.") from exc
    if not isinstance(value, dict) or set(value) - keys:
        raise PodcastError("The podcast request contains unsupported fields.")
    return value


def _subscription(row: dict[str, Any]) -> dict[str, Any]:
    rules = PodcastRules.stored(row.get("rules_json", "{}"))
    return {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "description": row["description"],
        "feedUrl": row["feed_url"],
        "autoProcess": bool(row["auto_process"]),
        "rules": rules.payload() if rules is not None else None,
        "lastCheckedAt": row["last_checked_at"],
        "error": row["error"],
        "episodeCount": row["episode_count"],
        "completedCount": row["completed_count"],
        "newCount": row["new_count"],
        "unreadCount": row["unread_count"],
        "attentionCount": row["attention_count"],
        # The remote cover URL stays in the backend; the UI loads the cached
        # copy from /api/podcasts/artwork/{id}?v={artworkVersion}. The version
        # changes with the cover URL, so a new cover gets a new image URL.
        "hasArtwork": bool(row.get("artwork_url")),
        "artworkVersion": artwork_version(row.get("artwork_url") or ""),
    }


# Bounded episode failure messages mapped to a stable category the UI labels.
_FAILURE_KINDS = {
    "This podcast episode exceeds the download size limit.": "too_large",
    "This episode exceeds the selected provider's audio size limit.": "too_large",
    "Configure a transcription provider in Settings before processing podcast episodes.": "provider_missing",
    "Podcast download storage is full. Remove an older download and retry.": "storage_full",
    "There is not enough free disk space for a podcast download.": "storage_full",
    "Podcast transcription failed. Open the transcript for details or retry the episode.": "transcription",
    "The linked transcript is unavailable. Retry this episode to create it again.": "transcription",
    "The transcript is ready, but its summary failed. Check the summary model and retry.": "summary",
    "The podcast host is currently unavailable. Try again later.": "download",
    "The podcast host returned an invalid redirect.": "download",
    "The podcast host redirected too many times.": "download",
    "The podcast host returned unsupported compressed data.": "download",
    "The podcast host returned an empty audio file.": "download",
    "The podcast host does not resolve to a public address.": "download",
    "Only public HTTP or HTTPS podcast URLs are supported.": "download",
    "Enter a valid public podcast feed URL.": "download",
}


def episode_failure_kind(row: dict[str, Any]) -> str:
    """Category of a failed episode; empty unless the episode failed."""
    if row["status"] != "failed":
        return ""
    return _FAILURE_KINDS.get(row["error"], "processing")


def _media_version(row: dict[str, Any]) -> str:
    # A stable episode GUID can point at a new enclosure. Include signed query
    # parameters conservatively, but omit fragments the HTTP server never sees.
    source = (row.get("media_url") or "").partition("#")[0]
    return sha256(source.encode()).hexdigest()[:16] if source else ""


def _episode(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "mediaVersion": _media_version(row),
        "title": row["title"],
        "description": row["description"],
        "publishedAt": row["published_at"],
        "durationSeconds": row["duration_seconds"],
        "status": row["status"],
        "transcriptId": row["transcript_id"],
        "downloadedBytes": row["downloaded_bytes"],
        "error": row["error"],
        "failureKind": episode_failure_kind(row),
        "isNew": not row["seen_at"],
        "readAt": row["read_at"],
        "playedAt": row["played_at"],
        "isUnread": row["status"] == "completed" and not row["read_at"] and not row["played_at"],
    }


async def podcast_library(request: web.Request) -> web.Response:
    result = await _service(request).library()
    result["subscriptions"] = [_subscription(row) for row in result["subscriptions"]]
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def podcast_search(request: web.Request) -> web.Response:
    return web.json_response({"items": await _service(request).search(request.query.get("q", ""))})


async def podcast_subscribe(request: web.Request) -> web.Response:
    body = await _body(request, {"feedUrl", "autoProcess"})
    if not isinstance(body.get("feedUrl"), str) or type(body.get("autoProcess", True)) is not bool:
        raise PodcastError("Provide a feed URL and a valid automatic-processing preference.")
    identifier = await _service(request).subscribe(body["feedUrl"], auto_process=body.get("autoProcess", True))
    return web.json_response({"id": identifier}, status=201)


async def podcast_subscription_update(request: web.Request) -> web.Response:
    body = await _body(request, {"autoProcess", "rules"})
    identifier = _id(request)
    if set(body) == {"rules"}:
        rules = PodcastRules.parse(body["rules"])
        updated = await _service(request, start=False).set_rules(identifier, rules)
    elif set(body) == {"autoProcess"} and type(body["autoProcess"]) is bool:
        updated = await _service(request).set_subscription(identifier, auto_process=body["autoProcess"])
    else:
        raise PodcastError("Provide a valid automatic-processing preference.")
    if not updated:
        raise web.HTTPNotFound()
    return web.json_response({"ok": True})


async def podcast_rules_preview(request: web.Request) -> web.Response:
    identifier = _id(request)
    body = await _body(request, {"rules"})
    rules = PodcastRules.parse(body.get("rules"))
    items = await _service(request, start=False).preview_rules(identifier, rules)
    if items is None:
        raise web.HTTPNotFound()
    return web.json_response({"items": items}, headers={"Cache-Control": "no-store"})


async def podcast_unsubscribe(request: web.Request) -> web.Response:
    if not await _service(request).unsubscribe(_id(request)):
        raise web.HTTPNotFound()
    return web.json_response({"ok": True})


async def podcast_episodes(request: web.Request) -> web.Response:
    try:
        offset = int(request.query.get("offset", "0"))
        if not 0 <= offset <= 100000:
            raise ValueError
    except ValueError as exc:
        raise PodcastError("Invalid episode page.") from exc
    view = request.query.get("view", "all")
    if view not in {"all", "unread"}:
        raise PodcastError("Invalid episode filter.")
    if "id" in request.match_info and "q" not in request.query and "filter" not in request.query:
        result = await _service(request).episodes(_id(request), offset=offset, unread_only=view == "unread")
        result["items"] = [_episode(row) for row in result["items"]]
        return web.json_response(result)

    identifier = _id(request) if "id" in request.match_info else request.query.get("subscription")
    if identifier is not None and not _ID.fullmatch(identifier):
        raise PodcastError("Invalid podcast subscription.")
    query = request.query.get("q", "").strip()
    if len(query) > 500:
        raise PodcastError("Episode search query is too long.")
    episode_filter = request.query.get("filter", view)
    if episode_filter not in {"all", "transcript", "unread"} or ("view" in request.query and view != episode_filter):
        raise PodcastError("Invalid episode filter.")
    if identifier is None and not query and episode_filter == "all":
        raise PodcastError("Choose a podcast, enter a search term or select a filter.")
    # Local title searches must not wake a dormant feed checker or queue.
    result = await _service(request, start=False).search_episodes(
        identifier, query=query, episode_filter=episode_filter, offset=offset
    )
    result["items"] = [{**_episode(row), "subscriptionId": row["subscription_id"]} for row in result["items"]]
    return web.json_response(result, headers={"Cache-Control": "no-store"})


async def podcast_episodes_seen(request: web.Request) -> web.Response:
    body = await _body(request, {"ids"})
    identifiers = body.get("ids")
    if (
        not isinstance(identifiers, list)
        or not identifiers
        or len(identifiers) > MAX_SEEN_BATCH
        or not all(isinstance(value, str) and _ID.fullmatch(value) for value in identifiers)
    ):
        raise PodcastError("Provide the episode IDs that were shown.")
    return web.json_response({"updated": await _service(request).mark_seen(identifiers)})


async def podcast_episode_progress(request: web.Request) -> web.Response:
    body = await _body(request, {"read", "played"})
    if not body or any(type(value) is not bool for value in body.values()):
        raise PodcastError("Provide a valid read or played state.")
    updated = await _service(request).set_episode_progress(
        _id(request), read=body.get("read"), played=body.get("played")
    )
    if not updated:
        raise web.HTTPNotFound()
    return web.json_response({"ok": True})


async def podcast_subscription_read(request: web.Request) -> web.Response:
    return web.json_response({"updated": await _service(request).mark_subscription_read(_id(request))})


async def podcast_transcript_read(request: web.Request) -> web.Response:
    return web.json_response({"updated": await _service(request).mark_transcript_read(_id(request))})


async def podcast_transcript_episode(request: web.Request) -> web.Response:
    episode = await _service(request).episode_for_transcript(_id(request))
    if episode is None:
        return web.json_response({"episode": None})
    return web.json_response(
        {
            "episode": {
                "id": episode["id"],
                "status": episode["status"],
                "subscriptionId": episode["subscription_id"],
                "mediaVersion": _media_version(episode),
            }
        }
    )


async def podcast_queue(request: web.Request) -> web.Response:
    if not await _service(request).queue(_id(request)):
        return web.json_response({"message": "This episode is already queued or processed."}, status=409)
    return web.json_response({"ok": True}, status=202)


async def podcast_refresh(request: web.Request) -> web.Response:
    await _service(request).request_refresh()
    return web.json_response({"ok": True}, status=202)


async def podcast_audio(request: web.Request) -> web.StreamResponse:
    upstream = await _service(request).open_audio(_id(request), range_header=request.headers.get("Range"))
    if upstream is None:
        raise web.HTTPNotFound()
    response = web.StreamResponse(status=upstream.status)
    try:
        response.headers.update({"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
        for name in ("Content-Length", "Content-Range", "Accept-Ranges"):
            if name in upstream.headers:
                response.headers[name] = upstream.headers[name]
        mime = upstream.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        response.content_type = mime if mime.startswith("audio/") else "application/octet-stream"
        await response.prepare(request)
        if request.method != "HEAD":
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                await response.write(chunk)
        await response.write_eof()
        return response
    except Exception:
        if not response.prepared:
            raise
        # Once media headers are sent, terminate a broken stream rather than
        # append a JSON error to audio or attempt a second HTTP response.
        if request.transport is not None:
            request.transport.close()
        return response
    finally:
        upstream.close()


_ARTWORK_VERSION = re.compile(r"^[0-9a-f]{12}$")


def artwork_version(url: str) -> str:
    """Opaque, URL-derived cache-busting token; never reveals the remote URL."""
    return sha256(url.encode()).hexdigest()[:12] if url else ""


async def podcast_artwork(request: web.Request) -> web.Response:
    # Covers arrive through the authenticated local backend because the
    # desktop CSP only admits same-origin and loopback images.
    found = await _service(request).artwork(_id(request))
    if found is None:
        raise web.HTTPNotFound()
    payload, content_type = found
    # Only a versioned URL may be cached: the subscription route is stable while
    # a feed refresh can change its cover. Unversioned requests (search results)
    # revalidate, which is cheap because the backend serves its disk cache.
    versioned = bool(_ARTWORK_VERSION.match(request.query.get("v", "")))
    cache_control = "private, max-age=31536000, immutable" if versioned else "private, no-cache"
    return web.Response(
        body=payload,
        content_type=content_type,
        headers={"Cache-Control": cache_control, "X-Content-Type-Options": "nosniff"},
    )


async def podcast_remove_download(request: web.Request) -> web.Response:
    if not await _service(request).remove_download(_id(request)):
        raise web.HTTPNotFound()
    return web.json_response({"ok": True})


def _failure_response(request: web.Request, exc: Exception, *, message: str, status: int) -> web.Response:
    # One content-free reference connects the toast to the Podcast console
    # entry. The HTTP middleware separately records completion and timing.
    reference = uuid4().hex
    resource = request.match_info.route.resource
    emit_event(
        logger.bind(component="podcasts"),
        "Podcast TLS certificate verification failed"
        if isinstance(exc, ClientConnectorCertificateError)
        else "Podcast request rejected"
        if status < 500
        else "Podcast request failed",
        level="ERROR" if status >= 500 else "WARNING",
        event="podcast.request.failed",
        workflow="podcasts",
        stage="http",
        trace_id=reference,
        outcome="failure" if status >= 500 else "rejected",
        error_category=type(exc).__name__,
        meta={"method": request.method, "route": resource.canonical if resource else "", "status": status},
    )
    return web.json_response({"message": message, "reference": reference}, status=status)


def register_podcast_routes(
    app: web.Application,
    *,
    factory: Callable[[], PodcastServicePort],
    should_start_immediately: Callable[[], bool] | None = None,
) -> None:
    # Construction is deferred until the aiohttp lifecycle starts (or until the
    # first podcast request when should_start_immediately() returns False);
    # create_app remains safe with narrow route fakes and does no disk or network work.
    service: PodcastServicePort | None = None
    started = False

    def ensure_service(start: bool) -> PodcastServicePort:
        nonlocal service, started
        if service is None:
            service = factory()
        if start and not started:
            service.start()
            started = True
        return service

    async def lifecycle(application: web.Application):
        if should_start_immediately is None or should_start_immediately():
            application[APP_PODCASTS] = ensure_service(True)
        else:
            # Install the resolver before aiohttp freezes application state.
            application[_LAZY_PODCASTS] = ensure_service
        try:
            yield
        finally:
            if service is not None:
                await service.close()

    def guarded(handler):
        async def call(request: web.Request):
            try:
                return await handler(request)
            except PodcastError as exc:
                return _failure_response(request, exc, message=str(exc), status=400)
            except ClientConnectorCertificateError as exc:
                return _failure_response(
                    request,
                    exc,
                    message=(
                        "The podcast host's TLS certificate could not be verified. "
                        "Check your network or proxy settings and try again."
                    ),
                    status=503,
                )
            except web.HTTPException:
                raise
            except Exception as exc:
                return _failure_response(request, exc, message="Podcast request failed. Please try again.", status=503)

        return call

    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/api/podcasts", guarded(podcast_library))
    app.router.add_get("/api/podcasts/search", guarded(podcast_search))
    app.router.add_get("/api/podcasts/artwork/{id}", guarded(podcast_artwork))
    app.router.add_post("/api/podcasts/subscriptions", guarded(podcast_subscribe))
    app.router.add_post("/api/podcasts/refresh", guarded(podcast_refresh))
    app.router.add_patch("/api/podcasts/subscriptions/{id}", guarded(podcast_subscription_update))
    app.router.add_post("/api/podcasts/subscriptions/{id}/rules/preview", guarded(podcast_rules_preview))
    app.router.add_delete("/api/podcasts/subscriptions/{id}", guarded(podcast_unsubscribe))
    app.router.add_get("/api/podcasts/subscriptions/{id}/episodes", guarded(podcast_episodes))
    app.router.add_post("/api/podcasts/subscriptions/{id}/read", guarded(podcast_subscription_read))
    app.router.add_get("/api/podcasts/episodes", guarded(podcast_episodes))
    app.router.add_post("/api/podcasts/episodes/seen", guarded(podcast_episodes_seen))
    app.router.add_patch("/api/podcasts/episodes/{id}", guarded(podcast_episode_progress))
    app.router.add_post("/api/podcasts/episodes/{id}/queue", guarded(podcast_queue))
    app.router.add_get("/api/podcasts/transcripts/{id}", guarded(podcast_transcript_episode))
    app.router.add_post("/api/podcasts/transcripts/{id}/read", guarded(podcast_transcript_read))
    app.router.add_get("/api/podcasts/episodes/{id}/audio", guarded(podcast_audio))
    app.router.add_delete("/api/podcasts/episodes/{id}/audio", guarded(podcast_remove_download))
