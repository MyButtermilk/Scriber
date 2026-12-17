"""Self-contained library and range responses for the offline browser smoke."""

from __future__ import annotations

import io
import wave
from typing import Any

from aiohttp import web

PODCAST_TRANSCRIPT_ID = "c" * 32
MEDIA_VERSION = "46ee5e191ecc6f17"
SHOWS = (
    ("Stadt im Wandel", "Studio West"),
    ("Zwischen den Zeilen", "Mira Vogt"),
    ("Weitblick", "Radio Nord"),
)
EPISODES = (
    ("Der Markt am alten Hafen", "Wie Innenhöfe im Sommer kühl bleiben", "Ein Bahnhof wird zum Kulturhaus"),
    ("Lesung im Hafen", "Die erste Seite", "Schreiben auf Reisen"),
    ("Änderungen beim Bahnverkehr", "Von Watt und Wellen", "Wanderwege im Norden"),
)


class PodcastSamples:
    def __init__(self, *, present: bool, timestamp: str):
        self.present = present
        self.large_shelf = False
        self.timestamp = timestamp
        self.directory_queries = 0
        self.local_queries: list[dict[str, str]] = []
        self.previews: list[dict[str, Any]] = []
        self.rules: dict[str, dict[str, Any]] = {}
        self.changes: list[dict[str, Any]] = []
        self.streams: list[str] = []
        self.progress: list[dict[str, Any]] = []
        self.reads: list[str] = []

    def register(self, app: web.Application) -> None:
        app.router.add_get("/api/podcasts", self.podcasts)
        app.router.add_get("/api/podcasts/search", self.directory)
        app.router.add_get("/api/podcasts/subscriptions/{id}/episodes", self.podcast_episodes)
        app.router.add_get("/api/podcasts/episodes/{id}/audio", self.podcast_audio)
        app.router.add_patch("/api/podcasts/episodes/{id}", self.podcast_mark)
        app.router.add_get("/api/podcasts/transcripts/{id}", self.podcast_for_transcript)
        app.router.add_post("/api/podcasts/transcripts/{id}/read", self.podcast_read)
        app.router.add_get("/api/podcasts/episodes", self.podcast_episodes)
        app.router.add_post("/api/podcasts/subscriptions/{id}/rules/preview", self.preview)
        app.router.add_patch("/api/podcasts/subscriptions/{id}", self.edit_rules)

    async def directory(self, request: web.Request) -> web.Response:
        self.directory_queries += 1
        return web.json_response({"items": []})

    @property
    def shows(self) -> tuple[tuple[str, str], ...]:
        # Exercise a scrolling rail, long words and badges together without
        # changing the ordinary samples used by the playback and search checks.
        if not self.large_shelf:
            return SHOWS
        long_title = "Stadtentwicklungsgesellschaften und Wohnungsbaugenossenschaften"
        return ((long_title, "Kommunalwirtschaftsredaktion"), *(SHOWS * 4)[1:])

    async def podcasts(self, request: web.Request) -> web.Response:
        new_count = 1234 if self.large_shelf else 0
        unread_count = 5678 if self.large_shelf else 1
        subscriptions = [
            {
                "id": f"{index:032x}",
                "title": title,
                "author": author,
                "description": "Geschichten aus dem Viertel und Gespräche mit seinen Bewohnern.",
                "feedUrl": f"https://example.invalid/{index}/feed",
                "hasArtwork": False,
                "autoProcess": index == 1,
                "rules": self.rules.get(f"{index:032x}", {"include": [], "exclude": [], "maxDurationMinutes": None}),
                "lastCheckedAt": self.timestamp,
                "error": "",
                "episodeCount": max(3, new_count + unread_count),
                "completedCount": unread_count,
                "newCount": new_count,
                "unreadCount": unread_count,
                "attentionCount": new_count + unread_count,
            }
            for index, (title, author) in enumerate(self.shows, 1)
            if self.present
        ]
        return web.json_response(
            {
                "subscriptions": subscriptions,
                "newCount": len(subscriptions) * new_count,
                "unreadCount": len(subscriptions) * unread_count,
                "attentionCount": len(subscriptions) * (new_count + unread_count),
                "activeCount": 0,
                "refreshIntervalMinutes": 60,
                "cacheLimitBytes": 0,
                "running": True,
                "refreshing": False,
            }
        )

    def episodes(self, number: int) -> list[dict[str, Any]]:
        if not self.present:
            return []
        samples = EPISODES * 4 if self.large_shelf else EPISODES
        return [
            {
                "id": f"{number * 10 + index:032x}",
                "subscriptionId": f"{number:032x}",
                "mediaVersion": MEDIA_VERSION,
                "title": title,
                "description": "Gespräche mit den Menschen, die das Viertel verändern.",
                "publishedAt": f"2026-11-{24 - 7 * index}T09:00:00Z",
                "durationSeconds": 1359 + index * 235,
                "status": "completed" if index == 0 else "available",
                "transcriptId": "" if index else PODCAST_TRANSCRIPT_ID if number == 1 else f"{number + 50:032x}",
                "downloadedBytes": 0,
                "error": "",
                "isNew": False,
                "readAt": "",
                "playedAt": "",
                "isUnread": index == 0,
            }
            for index, title in enumerate(samples[number - 1])
        ]

    async def podcast_episodes(self, request: web.Request) -> web.Response:
        owner = request.match_info.get("id")
        if not owner:
            self.local_queries.append(dict(request.query))
        shows = self.shows
        indexes = [int(owner, 16)] if owner else range(1, len(shows) + 1)
        query = request.query.get("q", "").casefold()
        view = request.query.get("filter", request.query.get("view", "all"))
        items = [
            item
            for number in indexes
            for item in self.episodes(number)
            if (query in item["title"].casefold() or query in shows[number - 1][0].casefold())
            and (view != "transcript" or item["transcriptId"])
            and (view != "unread" or item["isUnread"])
        ]
        offset = int(request.query.get("offset", "0"))
        return web.json_response({"items": items[offset : offset + 50], "total": len(items)})

    async def preview(self, request: web.Request) -> web.Response:
        draft = (await request.json())["rules"]
        self.previews.append(draft)
        items = []
        for episode in self.episodes(int(request.match_info["id"], 16)):
            item = {key: episode[key] for key in ("id", "title", "durationSeconds")}
            text = str(item["title"]).casefold()
            if any(word.casefold() in text for word in draft["exclude"]):
                reason = "excluded"
            elif draft["include"] and not any(word.casefold() in text for word in draft["include"]):
                reason = "no_match"
            elif draft["maxDurationMinutes"] and item["durationSeconds"] > draft["maxDurationMinutes"] * 60:
                reason = "too_long"
            else:
                reason = "match"
            items.append({**item, "reason": reason})
        return web.json_response({"items": items})

    async def edit_rules(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.changes.append(body)
        self.rules[request.match_info["id"]] = body["rules"]
        return web.json_response({"ok": True})

    async def podcast_for_transcript(self, request: web.Request) -> web.Response:
        episode = None
        if request.match_info["id"] == PODCAST_TRANSCRIPT_ID:
            episode = self.episodes(1)[0] if self.present else None
        return web.json_response({"episode": episode})

    async def podcast_read(self, request: web.Request) -> web.Response:
        self.reads.append(request.match_info["id"])
        return web.json_response({"updated": request.match_info["id"] == PODCAST_TRANSCRIPT_ID})

    async def podcast_audio(self, request: web.Request) -> web.Response:
        self.streams.append(request.match_info["id"])
        output = io.BytesIO()
        with wave.open(output, "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(8_000)
            writer.writeframes(bytes(8_000 * 2 * 75))
        data = output.getvalue()
        if int(request.match_info["id"], 16) == 11:
            return web.Response(body=data, content_type="audio/wav")
        headers = {"Accept-Ranges": "bytes"}
        start = request.http_range.start
        if start is not None:
            end = min(len(data), request.http_range.stop or len(data))
            headers["Content-Range"] = f"bytes {start}-{end - 1}/{len(data)}"
            return web.Response(body=data[start:end], headers=headers, status=206, content_type="audio/wav")
        return web.Response(body=data, headers=headers, content_type="audio/wav")

    async def podcast_mark(self, request: web.Request) -> web.Response:
        self.progress.append({"id": request.match_info["id"], "body": await request.json()})
        return web.json_response({"ok": True})
