"""Public podcast metadata and media transport. No account or API key is required."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import ssl
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote_plus, urlencode, urljoin, urlsplit, urlunsplit

if TYPE_CHECKING:
    import xml.etree.ElementTree as ET

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import DefaultResolver

from src.runtime.cancellation import to_thread_cancellation_barrier

MAX_FEED_BYTES = 5 * 1024 * 1024
MAX_AUDIO_BYTES = 256 * 1024 * 1024
MAX_FEED_EPISODES = 200
MAX_EPISODE_TITLE = 300
# Feed refresh, search and processing downloads share this pool.
SHARED_CONNECTIONS = 3
# Long-lived listening streams use their own pool so they cannot starve it.
PLAYBACK_CONNECTIONS = 4
# Cover artwork bursts (a whole library or search page) use their own small,
# cookie-less pool so they never delay feed refreshes or episode downloads.
ARTWORK_CONNECTIONS = 2
MAX_ARTWORK_BYTES = 2 * 1024 * 1024
MAX_SEARCH_ARTWORK = 1000
# Artwork is served from the local backend, so the type is checked twice: the
# declared header must be allowlisted and the bytes must carry its signature.
ARTWORK_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
_ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
_AUDIO_TYPES = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/flac": ".flac",
    "audio/webm": ".webm",
}


class PodcastError(ValueError):
    """Bounded, user-visible failure; never includes remote response bodies or URLs."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status if type(status) is int and 100 <= status <= 599 else None


def public_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(ch) < 33 for ch in value):
        raise PodcastError("Enter a valid public podcast feed URL.")
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError
        if parsed.port not in {None, 80, 443} or "%" in parsed.hostname:
            raise ValueError
        hostname = parsed.hostname.rstrip(".").lower()
        if hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
            raise ValueError
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError:
            address = None
        if address is not None and not address.is_global:
            raise ValueError
        return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path or "/", parsed.query, ""))
    except ValueError as exc:
        raise PodcastError("Only public HTTP or HTTPS podcast URLs are supported.") from exc


class PublicResolver(AbstractResolver):
    """Validate the addresses actually given to the connector, including redirects."""

    def __init__(self) -> None:
        self._resolver = DefaultResolver()

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[Any]:
        records = await self._resolver.resolve(host, port, socket.AddressFamily(family))
        if not records or any(not ipaddress.ip_address(item["host"]).is_global for item in records):
            raise PodcastError("The podcast host does not resolve to a public address.")
        return records

    async def close(self) -> None:
        await self._resolver.close()


@dataclass(frozen=True, slots=True)
class FeedEpisode:
    guid: str
    title: str
    description: str
    media_url: str
    extension: str
    published_at: str
    duration_seconds: int | None
    title_complete: bool = True
    identity_conflict: bool = False

    @property
    def has_guid(self) -> bool:
        # A URL fallback is sufficient for manual playback, not proof of a
        # publisher-stable episode identity.
        return bool(self.guid and self.guid != self.media_url and not self.identity_conflict)


@dataclass(frozen=True, slots=True)
class FeedVersion:
    """What a publisher needs to answer that a feed has not changed."""

    url: str
    headers: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class PodcastFeed:
    title: str
    author: str
    description: str
    website_url: str
    episodes: tuple[FeedEpisode, ...]
    # Optional public HTTPS cover image; empty when the feed declares none.
    artwork_url: str = ""
    # Absent when the publisher sends neither an ETag nor a modification date.
    version: FeedVersion | None = None


def artwork_url(value: object) -> str:
    """Return a public HTTPS image URL, or "" for anything else."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        candidate = public_url(value.strip())
    except PodcastError:
        return ""
    return candidate if urlsplit(candidate).scheme == "https" else ""


def artwork_type(payload: bytes) -> str:
    """Identify an allowlisted image by its signature, or return ""."""
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(payload) >= 12 and payload[:4] == b"RIFF" and payload[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _feed_artwork(channel: ET.Element) -> str:
    image = channel.find(f"{_ITUNES}image")
    if image is not None and (found := artwork_url(image.get("href", ""))):
        return found
    return artwork_url(channel.findtext("image/url", ""))


def _plain(value: str, limit: int = 1600) -> str:
    # Text after the last ">" holds no complete tag. Searching it from each "<" would
    # take quadratic time, and one long call to re stops every other thread.
    markup, end, rest = (value or "").rpartition(">")
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", markup + end) + rest).split())[:limit]


def _episode_duration(item: ET.Element) -> int | None:
    fields = item.findall(f"{_ITUNES}duration")
    if len(fields) != 1 or len(fields[0]):
        return None
    raw = (fields[0].text or "").strip()
    # RSS uses seconds, MM:SS or HH:MM:SS. Do not silently carry malformed
    # clock fields into the next minute/hour or parse an unbounded integer.
    if not re.fullmatch(r"[0-9]{1,6}(?::[0-5][0-9]){0,2}", raw):
        return None
    seconds = 0
    for field in raw.split(":"):
        seconds = seconds * 60 + int(field)
    return seconds if 0 < seconds <= 7 * 24 * 3600 else None


def _episode_title(item: ET.Element) -> tuple[str, bool]:
    # XML has already decoded escaped punctuation. Treat e.g. "<Trailer>"
    # as text, not as HTML to discard before applying an exclusion.
    titles = item.findall("title")
    # CDATA may still contain HTML entities, including letters within terms.
    title = " ".join(unescape("".join(titles[0].itertext())).split()) if titles else ""
    complete = len(titles) == 1 and not len(titles[0]) and 0 < len(title) <= MAX_EPISODE_TITLE
    return title[:MAX_EPISODE_TITLE] or "Untitled episode", complete


def unsigned_enclosure(url: str) -> str:
    """Compare common expiring links without dropping content selectors like ?episode=."""
    base, _, query = url.partition("?")
    if not query:
        return url
    kept = []
    for pair in query.split("&"):
        key = unquote_plus(pair.partition("=")[0]).lower()
        if key in {"sig", "signature", "token", "expires", "policy", "key-pair-id", "hdnea"} or key.startswith(
            ("x-amz-", "x-goog-")
        ):
            continue
        kept.append(pair)
    return base + ("?" + "&".join(kept) if kept else "")


_ET_RUNTIME: tuple[Any, type] | None = None


def _xml_et_runtime() -> tuple[Any, type]:
    global _ET_RUNTIME
    if _ET_RUNTIME is None:
        import xml.etree.ElementTree as et

        class _NoDTD(et.TreeBuilder):
            def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
                raise PodcastError("Podcast feeds with document type declarations are unsupported.")

        _ET_RUNTIME = (et, _NoDTD)
    return _ET_RUNTIME


def parse_feed(payload: bytes) -> PodcastFeed:
    if not payload or len(payload) > MAX_FEED_BYTES:
        raise PodcastError("The podcast feed is empty or too large.")
    et, no_dtd_cls = _xml_et_runtime()
    try:
        root = et.fromstring(payload, parser=et.XMLParser(target=no_dtd_cls()))
    except (et.ParseError, LookupError) as exc:
        raise PodcastError("This address did not return a valid RSS podcast feed.") from exc
    channel = root.find("channel")
    if channel is None:
        raise PodcastError("This address did not return an RSS podcast feed.")
    title = _plain(channel.findtext("title", ""), 240)
    if not title:
        raise PodcastError("The podcast feed has no title.")
    episodes: list[FeedEpisode] = []
    seen: dict[str, int] = {}
    seen_urls: dict[str, int] = {}
    # Parse every supplied item's metadata, then take the newest bounded set.
    for item in channel.findall("item")[:4000]:
        enclosure = item.find("enclosure")
        if enclosure is None:
            continue
        try:
            media_url = public_url(enclosure.get("url", ""))
        except PodcastError:
            continue
        mime = enclosure.get("type", "").lower().split(";", 1)[0]
        suffix = Path(urlsplit(media_url).path).suffix.lower()
        extension = _AUDIO_TYPES.get(mime) or (suffix if suffix in set(_AUDIO_TYPES.values()) else "")
        if not extension or (mime and not mime.startswith("audio/") and mime != "application/octet-stream"):
            continue
        identifiers = item.findall("guid")
        guid = (identifiers[0].text or "").strip() if len(identifiers) == 1 and not len(identifiers[0]) else ""
        if not guid or len(guid) > 4096:
            guid = media_url
        if guid in seen or media_url in seen_urls:
            # Keep the existing single manual entry for a duplicate. Conflicting
            # identifiers must not make its first occurrence a paid selection.
            for index in {seen.get(guid), seen_urls.get(media_url)}:
                if index is not None:
                    prior = episodes[index]
                    if prior.guid != guid or prior.media_url != media_url:
                        episodes[index] = replace(prior, identity_conflict=True)
            continue
        seen[guid] = seen_urls[media_url] = len(episodes)
        published = ""
        try:
            stamp = parsedate_to_datetime(item.findtext("pubDate", ""))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            published = stamp.astimezone(UTC).isoformat()
        except TypeError, ValueError, OverflowError:
            pass
        episode_title, title_complete = _episode_title(item)
        episodes.append(
            FeedEpisode(
                guid=guid,
                title=episode_title,
                description=_plain(item.findtext("description", "")),
                media_url=media_url,
                extension=extension,
                published_at=published,
                duration_seconds=_episode_duration(item),
                title_complete=title_complete,
            )
        )
    episodes.sort(key=lambda item: item.published_at, reverse=True)
    website = ""
    with suppress(PodcastError):
        website = public_url(channel.findtext("link", ""))
    return PodcastFeed(
        title,
        _plain(channel.findtext(f"{_ITUNES}author", ""), 240),
        _plain(channel.findtext("description", "")),
        website,
        tuple(episodes[:MAX_FEED_EPISODES]),
        _feed_artwork(channel),
    )


class PodcastHttp:
    """Bounded public-only pools with directory caching and rate limiting.

    Feed refreshes, search and processing downloads share one small pool.
    Listening uses a separate small pool: a playback stream can stay open for
    the whole episode and must never starve refreshes or downloads.
    """

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._stream_session: aiohttp.ClientSession | None = None
        self._artwork_session: aiohttp.ClientSession | None = None
        # Directory artwork of recent search results, keyed by result ID (which
        # equals the future subscription ID). The URL never reaches the UI.
        self._search_artwork: dict[str, str] = {}
        self._search_lock = asyncio.Lock()
        self._last_search = 0.0
        self._cache: dict[str, tuple[float, list[dict[str, str]]]] = {}

    @staticmethod
    def _new_session(*, limit: int, cookies: bool = True) -> aiohttp.ClientSession:
        # Use the OS certificate policy, including managed Windows trust,
        # without changing TLS settings for unrelated provider clients.
        import truststore

        tls = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=PublicResolver(), limit=limit, ttl_dns_cache=60, ssl=tls),
            timeout=aiohttp.ClientTimeout(total=45, connect=15, sock_read=20),
            headers={"User-Agent": "Scriber-Podcasts/1.0", "Accept-Encoding": "identity"},
            trust_env=False,
            auto_decompress=False,
            # None keeps aiohttp's default jar for the existing pools.
            cookie_jar=None if cookies else aiohttp.DummyCookieJar(),
        )

    def _client(self) -> aiohttp.ClientSession:
        if self._session is None:
            self._session = self._new_session(limit=SHARED_CONNECTIONS)
        return self._session

    def _stream_client(self) -> aiohttp.ClientSession:
        if self._stream_session is None:
            self._stream_session = self._new_session(limit=PLAYBACK_CONNECTIONS)
        return self._stream_session

    def _artwork_client(self) -> aiohttp.ClientSession:
        if self._artwork_session is None:
            self._artwork_session = self._new_session(limit=ARTWORK_CONNECTIONS, cookies=False)
        return self._artwork_session

    async def _response(
        self,
        url: str,
        *,
        media: bool = False,
        streaming: bool = False,
        range_header: str | None = None,
        artwork: bool = False,
        known: FeedVersion | None = None,
        requested: list[str] | None = None,
    ) -> aiohttp.ClientResponse:
        current = public_url(url)
        if artwork and urlsplit(current).scheme != "https":
            raise PodcastError("Podcast artwork must use HTTPS.")
        client = self._stream_client() if streaming else self._artwork_client() if artwork else self._client()
        timeout = (
            aiohttp.ClientTimeout(total=20, connect=10, sock_read=10)
            if artwork
            else aiohttp.ClientTimeout(total=None if streaming else (900 if media else 45), connect=15, sock_read=30)
        )
        for _ in range(6):
            headers = {"Range": range_header} if range_header else {}
            # A redirect may lead to another file since then, so the version
            # counts only for the address that sent it.
            conditional = known is not None and known.url == current
            if known is not None and conditional:
                headers.update(known.headers)
            if requested is not None:
                requested.append(current)
            response = await client.get(current, allow_redirects=False, headers=headers, timeout=timeout)
            if conditional and response.status == 304:
                return response
            if response.status in {301, 302, 303, 307, 308}:
                target = response.headers.get("Location", "")
                response.release()
                if not target:
                    raise PodcastError("The podcast host returned an invalid redirect.")
                current = public_url(urljoin(current, target))
                if artwork and urlsplit(current).scheme != "https":
                    raise PodcastError("Podcast artwork must use HTTPS.")
                continue
            if response.status not in ({200, 206, 416} if streaming else {200}):
                response.release()
                raise PodcastError(
                    "The podcast host is currently unavailable. Try again later.", status=response.status
                )
            if response.headers.get("Content-Encoding", "identity").strip().casefold() not in {"", "identity"}:
                response.release()
                raise PodcastError("The podcast host returned unsupported compressed data.")
            return response
        raise PodcastError("The podcast host redirected too many times.")

    async def stream(self, url: str, *, range_header: str | None = None) -> aiohttp.ClientResponse:
        # Only one bounded byte-range header crosses this boundary. Cookies,
        # backend credentials and other browser headers never reach publishers.
        if range_header is not None and not re.fullmatch(r"bytes=(?:\d{1,20}-\d{0,20}|-\d{1,20})", range_header):
            raise PodcastError("Invalid podcast audio range.")
        return await self._response(url, streaming=True, range_header=range_header)

    async def _bytes(self, url: str) -> bytes:
        answer = await self._versioned_bytes(url, None)
        assert answer is not None  # Only a known version can be unchanged.
        return answer[0]

    async def _versioned_bytes(self, url: str, known: FeedVersion | None) -> tuple[bytes, FeedVersion | None] | None:
        requested: list[str] = []
        response = await self._response(url, known=known, requested=requested)
        try:
            if response.status == 304:
                return None
            headers = tuple(
                (request, value)
                for request, answer in (("If-None-Match", "ETag"), ("If-Modified-Since", "Last-Modified"))
                if (value := response.headers.get(answer, "")) and len(value) <= 500
            )
            content = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                content.extend(chunk)
                if len(content) > MAX_FEED_BYTES:
                    raise PodcastError("The podcast feed is too large.")
            return bytes(content), FeedVersion(requested[-1], headers) if headers else None
        finally:
            response.release()

    def search_artwork(self, identifier: str) -> str:
        """Artwork that a recent directory search reported for this result ID."""
        return self._search_artwork.get(identifier, "")

    async def artwork(self, url: str) -> tuple[bytes, str]:
        """Fetch one bounded cover image over HTTPS without cookies.

        Returns the bytes and their verified content type. Only JPEG, PNG and
        WebP are accepted, and the declared type must match the signature.
        """
        response = await self._response(url, artwork=True)
        try:
            declared = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if declared not in ARTWORK_TYPES:
                raise PodcastError("The podcast artwork is not a supported image.")
            if response.content_length is not None and response.content_length > MAX_ARTWORK_BYTES:
                raise PodcastError("The podcast artwork is too large.")
            content = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                content.extend(chunk)
                if len(content) > MAX_ARTWORK_BYTES:
                    raise PodcastError("The podcast artwork is too large.")
            if artwork_type(bytes(content)) != declared:
                raise PodcastError("The podcast artwork is not a supported image.")
            return bytes(content), declared
        finally:
            response.release()

    async def feed(self, url: str) -> PodcastFeed:
        feed = await self.changed_feed(url, None)
        assert feed is not None  # Only a known version can be unchanged.
        return feed

    async def changed_feed(self, url: str, known: FeedVersion | None) -> PodcastFeed | None:
        """Return the feed, or None if the publisher confirms the known version."""
        answer = await self._versioned_bytes(url, known)
        if answer is None:
            return None
        payload, version = answer
        return replace(await asyncio.to_thread(parse_feed, payload), version=version)

    async def search(self, query: str) -> list[dict[str, str]]:
        query = " ".join(query.split())
        if not 2 <= len(query) <= 160:
            raise PodcastError("Enter between 2 and 160 characters to search podcasts.")
        key = query.casefold()
        async with self._search_lock:
            cached = self._cache.get(key)
            if cached and time.monotonic() - cached[0] < 900:
                return cached[1]
            delay = 3.1 - (time.monotonic() - self._last_search)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last_search = time.monotonic()
            params = urlencode(
                {"term": query, "media": "podcast", "entity": "podcast", "country": "DE", "limit": 20}, quote_via=quote
            )
            try:
                body = json.loads(await self._bytes(f"https://itunes.apple.com/search?{params}"))
            except (ValueError, UnicodeError) as exc:
                raise PodcastError("Podcast search is temporarily unavailable. You can still add an RSS feed.") from exc
            results = []
            if not isinstance(body, dict) or not isinstance(body.get("results"), list):
                raise PodcastError("Podcast search is temporarily unavailable. You can still add an RSS feed.")
            for item in body["results"][:20]:
                if not isinstance(item, dict):
                    continue
                try:
                    feed_url = public_url(item.get("feedUrl", ""))
                except PodcastError:
                    continue
                identifier = sha256(feed_url.encode()).hexdigest()[:32]
                cover = artwork_url(item.get("artworkUrl600")) or artwork_url(item.get("artworkUrl100"))
                if cover:
                    self._search_artwork.pop(identifier, None)
                    while len(self._search_artwork) >= MAX_SEARCH_ARTWORK:
                        self._search_artwork.pop(next(iter(self._search_artwork)))
                    self._search_artwork[identifier] = cover
                results.append(
                    {
                        "id": identifier,
                        "title": _plain(str(item.get("collectionName", "")), 240),
                        "author": _plain(str(item.get("artistName", "")), 240),
                        "feedUrl": feed_url,
                    }
                )
            if len(self._cache) >= 50:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (time.monotonic(), results)
            return results

    async def download(self, url: str, target: Path, *, max_bytes: int) -> int:
        max_bytes = min(max_bytes, MAX_AUDIO_BYTES)
        response = await self._response(url, media=True)
        partial = target.with_suffix(target.suffix + ".part")
        written = 0
        try:
            if response.content_length is not None and response.content_length > max_bytes:
                raise PodcastError("This podcast episode exceeds the download size limit.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with partial.open("wb") as file:
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    written += len(chunk)
                    if written > max_bytes:
                        raise PodcastError("This podcast episode exceeds the download size limit.")
                    await to_thread_cancellation_barrier(file.write, chunk)
            if written == 0:
                raise PodcastError("The podcast host returned an empty audio file.")
            await to_thread_cancellation_barrier(partial.replace, target)
            return written
        finally:
            response.release()
            partial.unlink(missing_ok=True)

    async def close(self) -> None:
        session, stream_session, artwork_session = self._session, self._stream_session, self._artwork_session
        self._session = self._stream_session = self._artwork_session = None
        try:
            if stream_session is not None:
                await stream_session.close()
        finally:
            try:
                if artwork_session is not None:
                    await artwork_session.close()
            finally:
                if session is not None:
                    await session.close()
