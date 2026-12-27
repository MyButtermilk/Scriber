from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.podcast_routes import register_podcast_routes
from src.podcasts.feeds import FeedEpisode, PodcastFeed, PodcastHttp
from src.podcasts.processor import PodcastProcessor
from src.podcasts.service import PodcastService
from src.podcasts.store import PodcastStore

pytestmark = pytest.mark.usefixtures("controller_database")

EPISODES = "/api/podcasts/episodes"


def _feed(title: str, *episodes: str) -> PodcastFeed:
    items = tuple(
        FeedEpisode(f"guid-{i}", name, "Description only", f"https://audio.example/{i}.mp3", ".mp3", "", 1800)
        for i, name in enumerate(episodes)
    )
    return PodcastFeed(title, "Author only", "", "", items)


@asynccontextmanager
async def _library(root: Path):
    transport = Mock(spec=PodcastHttp)
    # These tests seed episode states directly. The transcript filter reads
    # its own deliberately minimal history, independently of any worker.
    processor = Mock(spec=PodcastProcessor, history_path=None)
    service = PodcastService(root, processor, transport=transport, startup_delay=600)
    app = web.Application()
    register_podcast_routes(app, factory=lambda: service)
    async with TestClient(TestServer(app)) as client:
        yield client, service._store
    assert transport.method_calls == [call.close()]
    assert processor.method_calls == []
    assert service._store._writer is None
    assert not service._store._read_connections


@pytest.mark.asyncio
async def test_episode_and_reader_share_opaque_version_after_enclosure_changes(tmp_path: Path) -> None:
    async with _library(tmp_path) as (client, store):
        store.initialize()
        feed = _feed("Podcast", "Interview")
        subscription = store.add("https://a.example/feed", feed, auto_process=False)
        episode = store.episodes(subscription)["items"][0]
        transcript_id = "a" * 32
        store.update(episode["id"], status="completed", transcript_id=transcript_id)
        versions = []
        for suffix in ("?token=private", "?token=private#t=50", "?token=rotated"):
            source = feed.episodes[0].media_url + suffix
            store.refresh(subscription, replace(feed, episodes=(replace(feed.episodes[0], media_url=source),)))
            version = sha256(source.partition("#")[0].encode()).hexdigest()[:16]
            search = await (await client.get(EPISODES, params={"q": "Interview"})).json()
            page = await (await client.get(f"/api/podcasts/subscriptions/{subscription}/episodes")).json()
            detail = await (await client.get(f"/api/podcasts/transcripts/{transcript_id}")).json()
            for item in (search["items"][0], page["items"][0], detail["episode"]):
                assert item["id"] == episode["id"] and item["mediaVersion"] == version
                assert "audio.example" not in repr(item) and "token=" not in repr(item)
            versions.append(version)
        assert versions[0] == versions[1] != versions[2]


@pytest.mark.asyncio
async def test_local_episode_search_is_literal_scoped_and_never_marks_results(tmp_path: Path) -> None:
    async with _library(tmp_path) as (client, store):
        store.initialize()
        show = "Größenwahn"
        first = store.add("https://a.example/feed", _feed(show, "Köln"), auto_process=False)
        store.refresh(first, _feed(show, "Köln", "Fußgänger 100%_heute"))
        other = store.add("https://b.example/feed", _feed("Radio", "KÖLN", "100Xheute"), auto_process=False)
        before = store.episodes(first)
        for query in (" FUSSGÄNGER ", "%", "_", "100%_"):
            response = await client.get(EPISODES, params={"q": query})
            assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
            page = await response.json()
            assert page["total"] == 1
            item = page["items"][0]
            assert item["title"] == "Fußgänger 100%_heute"
            assert item["subscriptionId"] == first and item["isNew"]
            assert not {"media_url", "guid", "feedUrl", "subscription_id"}.intersection(item)

        for query in ("' OR 1=1 --", "Description only", "Author only", "audio.example"):
            assert await (await client.get(EPISODES, params={"q": query})).json() == {"items": [], "total": 0}
        page = await (await client.get(EPISODES, params={"q": "GRO\u0308SSENWAHN"})).json()
        assert page["total"] == 2 and {row["subscriptionId"] for row in page["items"]} == {first}
        page = await (await client.get(EPISODES, params={"q": "köln"})).json()
        assert {row["subscriptionId"] for row in page["items"]} == {first, other}
        scoped = f"/api/podcasts/subscriptions/{first}/episodes"
        page = await (await client.get(EPISODES, params={"q": "köln", "subscription": first})).json()
        assert page["total"] == 1 and page == await (await client.get(scoped, params={"q": "köln"})).json()
        all_items = await (await client.get(EPISODES, params={"subscription": first, "filter": "all"})).json()
        legacy = await (await client.get(scoped)).json()
        assert all_items == {"items": [dict(row, subscriptionId=first) for row in legacy["items"]], "total": 2}
        assert store.episodes(first) == before
        assert store.remove(other)
        assert (await (await client.get(EPISODES, params={"q": "köln"})).json())["total"] == 1
        assert (await (await client.get(EPISODES, params={"subscription": other})).json())["total"] == 0


@pytest.mark.asyncio
async def test_local_episode_search_validates_scope_and_bounds_without_creating_a_library(tmp_path: Path) -> None:
    async with _library(tmp_path) as (client, store):
        for params in (
            {},
            {"q": "  ", "filter": "all"},
            {"q": "x" * 501},
            {"subscription": "broken", "q": "x"},
            {"subscription": "", "q": "x"},
            {"q": "x", "filter": "new"},
            {"filter": "unread", "view": "all"},
            {"q": "x", "offset": "-1"},
            {"q": "x", "offset": "100001"},
        ):
            assert (await client.get(EPISODES, params=params)).status == 400
        response = await client.get(EPISODES, params={"q": "x" * 500, "offset": "100000"})
        assert await response.json() == {"items": [], "total": 0}
        assert not store.path.exists()


@pytest.mark.asyncio
async def test_transcript_filter_checks_saved_status_without_loading_text_or_starting_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src import database

    history = tmp_path / "Verlauf #1 %Ü.db"
    # A controller can be bound to a different history than a fresh path lookup.
    monkeypatch.setenv("SCRIBER_DATABASE_PATH", str(tmp_path / "other.db"))
    monkeypatch.setattr(database, "_DB_PATH", history)
    async with _library(tmp_path) as (client, store):
        store.initialize()
        names = ("Ready", "Summary", "No summary", "Reserved", "Failed", "Removed", "Deleting", "Wrong type")
        subscription = store.add("https://a.example/feed", _feed("Radio", *names), auto_process=False)
        assert await (await client.get(EPISODES, params={"filter": "transcript"})).json() == {"items": [], "total": 0}
        assert not history.exists()
        ids = {row["title"]: row["id"] for row in store.episodes(subscription)["items"]}
        statuses = {"Summary": "summarizing", "No summary": "failed", "Reserved": "downloading", "Failed": "failed"}
        with closing(sqlite3.connect(history)) as con, con:
            # No content, summary, word or speaker columns are available to this query.
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE transcripts (id TEXT PRIMARY KEY, type TEXT, status TEXT, step TEXT)")
            for name in names:
                store.update(
                    ids[name], status=statuses.get(name, "completed"), transcript_id=ids[name], downloaded_bytes=20
                )
                if name not in {"Reserved", "Removed"}:
                    con.execute(
                        "INSERT INTO transcripts VALUES (?,?,?,?)",
                        (
                            ids[name],
                            "youtube" if name == "Wrong type" else "file",
                            "failed" if name == "Failed" else "completed",
                            "Deleting" if name == "Deleting" else "",
                        ),
                    )
            con.commit()
            before = store.episodes(subscription)
            page = await (await client.get(EPISODES, params={"filter": "transcript"})).json()
            assert page["total"] == 3
            assert {item["title"] for item in page["items"]} == {"Ready", "Summary", "No summary"}
            con.execute("DELETE FROM transcripts WHERE id=?", (ids["Summary"],))
            con.commit()
            page = await (await client.get(EPISODES, params={"filter": "transcript", "q": "summary"})).json()
            assert page["total"] == 1 and page["items"][0]["title"] == "No summary"
        assert store.episodes(subscription) == before


@pytest.mark.asyncio
async def test_library_unread_filter_preserves_independent_read_and_played_markers(tmp_path: Path) -> None:
    async with _library(tmp_path) as (client, store):
        store.initialize()
        first = store.add("https://a.example/feed", _feed("Radio", "Open", "Read", "Played"), auto_process=False)
        other = store.add("https://b.example/feed", _feed("Extra", "Open"), auto_process=False)
        for subscription in (first, other):
            for row in store.episodes(subscription)["items"]:
                store.update(row["id"], status="completed", transcript_id=row["id"])
                if row["title"] == "Read":
                    store.set_progress(row["id"], read=True)
                elif row["title"] == "Played":
                    store.set_progress(row["id"], played=True)
        page = await (await client.get(EPISODES, params={"filter": "unread"})).json()
        assert page["total"] == 2 and {item["subscriptionId"] for item in page["items"]} == {first, other}
        assert all(item["isUnread"] and not item["readAt"] and not item["playedAt"] for item in page["items"])
        page = await (await client.get(EPISODES, params={"q": "radio", "filter": "unread"})).json()
        assert page["total"] == 1 and page["items"][0]["title"] == "Open"


def test_large_library_pages_are_stable_even_when_all_dates_tie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setattr("src.podcasts.store.now_iso", lambda: "2026-01-01T00:00:00+00:00")
    store = PodcastStore(tmp_path / "subscriptions.db")
    request.addfinalizer(store.close)
    store.initialize()
    store.add(
        "https://feeds.example/0",
        _feed("Magazin 00", *(f"Magazin 00 Folge {j:02} " + "Langer Titel " * 18 + "Überblick" for j in range(24))),
        auto_process=False,
    )
    now = "2026-01-01T00:00:00+00:00"
    with closing(sqlite3.connect(store.path)) as con, con:
        subs = [
            (
                f"{i:032x}",
                f"https://feeds.example/{i}",
                f"Magazin {i:02}",
                "Author only",
                "",
                "",
                0,
                now,
                "",
                "",
                "",
                "{}",
                "",
                f"gen-{i}",
            )
            for i in range(1, 100)
        ]
        con.executemany(
            """INSERT INTO subscriptions (
                id,feed_url,title,author,description,website_url,auto_process,created_at,
                last_checked_at,error,artwork_url,rules_json,retired_through,generation
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            subs,
        )
        episodes = [
            (
                f"{i:016x}{j:016x}",
                f"{i:032x}",
                f"guid-{j}",
                f"Magazin {i:02} Folge {j:02} " + "Langer Titel " * 18 + "Überblick",
                "Description only",
                f"https://audio.example/{j}.mp3",
                ".mp3",
                "",
                1800,
                now,
                "available",
                "",
                0,
                0,
                "",
                now,
                now,
                "",
                "",
                "",
            )
            for i in range(1, 100)
            for j in range(24)
        ]
        con.executemany(
            """INSERT INTO episodes (
                id,subscription_id,guid,title,description,media_url,extension,published_at,
                duration_seconds,discovered_at,status,transcript_id,downloaded_bytes,download_only,
                error,updated_at,seen_at,read_at,played_at,auto_hold
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            episodes,
        )
        expected = [row[0] for row in con.execute("SELECT id FROM episodes ORDER BY id DESC")]
    assert len(expected) == 2400
    for offset in (0, 50, 100, 1150, 1200, 2300, 2350, 2400, 5000):
        page = store.episodes(None, query="ÜBERBLICK", offset=offset)
        assert page["total"] == len(expected)
        assert [row["id"] for row in page["items"]] == expected[offset : offset + 50]
    assert store.episodes(None, query="magazin 42")["total"] == 24
