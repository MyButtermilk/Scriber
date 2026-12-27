from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.podcast_routes import register_podcast_routes
from src.podcasts.feeds import FeedEpisode, PodcastFeed, PodcastHttp
from src.podcasts.processor import PodcastProcessor
from src.podcasts.rules import PodcastRules
from src.podcasts.service import PodcastService
from src.podcasts.store import PodcastStore

SUBSCRIPTIONS = "/api/podcasts/subscriptions"
EMPTY = {"include": [], "exclude": [], "maxDurationMinutes": None}
RULES = {"include": ["Fußball", "Köln", "100%_"], "exclude": ["Trailer"], "maxDurationMinutes": 30}


def _episode(index: int, title: str, duration: int | None = 900) -> FeedEpisode:
    return FeedEpisode(
        str(index), title, "Private description", f"https://audio.example/{index}.mp3", ".mp3", "", duration
    )


def _feed(*items: FeedEpisode) -> PodcastFeed:
    return PodcastFeed("Köln", "Private author", "", "", items)


@asynccontextmanager
async def _routes(root: Path):
    transport = Mock(spec=PodcastHttp)
    processor = Mock(spec=PodcastProcessor, history_path=None)
    service = PodcastService(root, processor, transport=transport, startup_delay=600)
    app = web.Application()
    register_podcast_routes(app, factory=lambda: service, should_start_immediately=lambda: False)
    async with TestClient(TestServer(app)) as client:
        yield client, service, service._store
    assert processor.method_calls == []
    assert transport.method_calls == [call.close()]


@pytest.mark.asyncio
async def test_preview_reads_only_latest_local_titles_and_save_does_not_run_recovery(tmp_path: Path) -> None:
    async with _routes(tmp_path) as (client, service, store):
        store.initialize()
        episodes = [
            replace(_episode(i, f"Köln {i}"), published_at=f"2026-03-{i:02}T00:00:00+00:00") for i in range(1, 25)
        ]
        identifier = store.add("https://a.example/feed", _feed(*episodes), auto_process=True)
        store.add("https://b.example/feed", _feed(_episode(30, "Other show")), auto_process=False)
        active = store.episodes(identifier)["items"][0]
        store.update(active["id"], status="transcribing", transcript_id="a" * 32)
        before = store.episodes(identifier)
        # A previous installation with no rules column and unfinished work.
        with closing(sqlite3.connect(store.path)) as con:
            con.execute("ALTER TABLE subscriptions DROP COLUMN rules_json")
        path = f"{SUBSCRIPTIONS}/{identifier}"
        response = await client.post(f"{path}/rules/preview", json={"rules": RULES})
        assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
        preview = await response.json()
        assert preview == {
            "items": [
                {"id": row["id"], "title": row["title"], "durationSeconds": 900, "reason": "match"}
                for row in before["items"][:20]
            ]
        }
        assert "rules_json" not in store.subscription(identifier)
        assert await (await client.patch(path, json={"rules": RULES})).json() == {"ok": True}
        assert store.episodes(identifier) == before
        assert not service._ready and not service._started
        assert not service._wake.is_set() and not service._refresh_wake.is_set()
        assert store.subscription(identifier)["auto_process"] == 1
        reopened = PodcastStore(store.path)
        assert PodcastRules.stored(reopened.subscription(identifier)["rules_json"]).payload() == RULES


@pytest.mark.asyncio
async def test_preview_reasons_match_future_queue_and_never_reschedule_existing_episodes(tmp_path: Path) -> None:
    async with _routes(tmp_path) as (client, _, store):
        store.initialize()
        examples = [
            (_episode(1, "FUSSBALL live", 1800), "match"),
            (_episode(2, "KO\u0308LN im Gespräch"), "match"),
            (_episode(3, "100%_heute"), "match"),
            (_episode(4, "100Xaheute"), "no_match"),
            (_episode(5, "Fußball – TRAILER"), "excluded"),
            (_episode(6, "Köln heute", 1801), "too_long"),
            (_episode(7, "Köln ohne Zeit", None), "unknown_duration"),
            (_episode(8, "Köln am Abend", 0), "unknown_duration"),
        ]
        old = _feed(*(episode for episode, _ in examples))
        identifier = store.add("https://a.example/feed", old, auto_process=False)
        path = f"{SUBSCRIPTIONS}/{identifier}"
        preview = await (await client.post(f"{path}/rules/preview", json={"rules": RULES})).json()
        assert {item["title"]: item["reason"] for item in preview["items"]} == {
            episode.title: reason for episode, reason in examples
        }
        assert (await client.patch(path, json={"rules": RULES})).status == 200
        library = await client.get("/api/podcasts")
        subscription = (await library.json())["subscriptions"][0]
        assert library.headers["Cache-Control"] == "no-store"
        assert subscription["rules"] == RULES and subscription["autoProcess"] is False
        assert "rules_json" not in subscription
        assert store.refresh(identifier, _feed(_episode(9, "Fußball"))).queued == 0
        assert (await client.patch(path, json={"autoProcess": True})).status == 200
        assert store.refresh(identifier, old)[:2] == (0, 0)
        assert store.active_count() == 0
        future = _feed(*(_episode(i + 10, item.title, item.duration_seconds) for i, (item, _) in enumerate(examples)))
        assert store.refresh(identifier, future)[:2] == (3, 8)
        assert store.refresh(identifier, future)[:2] == (0, 0)
        rows = {row["guid"]: row for row in store.episodes(identifier)["items"]}
        for i, (_, reason) in enumerate(examples):
            assert rows[str(i + 1)]["status"] == "available"
            new = rows[str(i + 10)]
            assert new["status"] == ("queued" if reason == "match" else "available")
            assert new["seen_at"] == "" and new["transcript_id"] == ""
        # Manual queue still works even where missing duration blocked automation.
        manual = rows["16"]["id"]
        assert (await client.post(f"/api/podcasts/episodes/{manual}/queue")).status == 202
        before = store.episodes(identifier)
        assert (await client.patch(path, json={"rules": EMPTY})).status == 200
        assert store.episodes(identifier) == before
        assert store.refresh(identifier, future)[:2] == (0, 0)
        assert store.refresh(identifier, _feed(_episode(19, "Trailer", None)))[:2] == (1, 1)


@pytest.mark.asyncio
async def test_invalid_or_missing_rules_never_broaden_automatic_processing(tmp_path: Path) -> None:
    async with _routes(tmp_path) as (client, service, store):
        path = f"{SUBSCRIPTIONS}/{'a' * 32}"
        assert (await client.post(f"{path}/rules/preview", json={"rules": EMPTY})).status == 404
        assert (await client.patch(path, json={"rules": EMPTY})).status == 404
        assert not store.path.exists()
        store.initialize()
        identifier = store.add("https://a.example/feed", _feed(), auto_process=True)
        path = f"{SUBSCRIPTIONS}/{identifier}"
        assert await (await client.post(f"{path}/rules/preview", json={"rules": EMPTY})).json() == {"items": []}
        assert (await client.patch(path, json={"rules": RULES})).status == 200
        for invalid in (
            None,
            {},
            {**EMPTY, "unknown": "private"},
            {**EMPTY, "include": "private"},
            {**EMPTY, "exclude": ["private"] * 13},
            {**EMPTY, "include": ["private" * 10]},
            {**EMPTY, "include": [" "]},
            {**EMPTY, "exclude": [1]},
            {**EMPTY, "exclude": ["private\nterm"]},
            *({**EMPTY, "maxDurationMinutes": value} for value in (True, 1.5, 0, 1441, "30")),
        ):
            for response in (
                await client.patch(path, json={"rules": invalid}),
                await client.post(f"{path}/rules/preview", json={"rules": invalid}),
            ):
                assert response.status == 400
                assert "private" not in await response.text()
        assert (await client.patch(path, json={"autoProcess": False, "rules": EMPTY})).status == 400
        assert store.subscription(identifier)["auto_process"] == 1
        assert PodcastRules.stored(store.subscription(identifier)["rules_json"]).payload() == RULES
        assert not service._started
        with closing(sqlite3.connect(store.path)) as con, con:
            con.execute("UPDATE subscriptions SET rules_json='invalid'")
        assert store.refresh(identifier, _feed(_episode(1, "Köln")))[:2] == (0, 1)
        assert (await (await client.get("/api/podcasts")).json())["subscriptions"][0]["rules"] is None
        assert (await client.patch(path, json={"rules": EMPTY})).status == 200
        assert store.refresh(identifier, _feed(_episode(1, "Köln"), _episode(2, "Neu")))[:2] == (1, 1)
        assert store.remove(identifier)
        assert (await client.post(f"{path}/rules/preview", json={"rules": EMPTY})).status == 404
        assert (await client.patch(path, json={"rules": EMPTY})).status == 404


@pytest.mark.asyncio
async def test_refresh_uses_rules_saved_while_the_feed_was_in_flight(tmp_path: Path) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed_feed(url: str) -> PodcastFeed:
        started.set()
        await release.wait()
        return _feed(_episode(1, "Trailer"), _episode(2, "Sendung", None))

    transport = Mock(spec=PodcastHttp)
    transport.feed.side_effect = delayed_feed
    processor = Mock(spec=PodcastProcessor, history_path=None)
    notify = AsyncMock()
    service = PodcastService(tmp_path, processor, transport=transport, notify=notify)
    try:
        await service.library()
        identifier = service._store.add("https://a.example/feed", _feed(), auto_process=True)
        task = asyncio.create_task(service._refresh())
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert await service.set_rules(identifier, PodcastRules(exclude=("Trailer",)))
        finally:
            release.set()
            await task
        event = notify.await_args.args[0]
        assert (event["count"], event["queuedCount"]) == (2, 1)
        assert "Trailer" not in repr(event)
        assert service._store.claim()["title"] == "Sendung"
        assert processor.method_calls == []
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_rules_save_cannot_deadlock_with_a_download_lookup(tmp_path: Path, monkeypatch) -> None:
    async with _routes(tmp_path) as (client, service, store):
        assert (await client.get("/api/podcasts")).status == 200
        identifier = store.add("https://a.example/feed", _feed(_episode(1, "Neu")), auto_process=False)
        episode = store.episodes(identifier)["items"][0]
        entered = asyncio.Event()
        release = asyncio.Event()
        lookup = service.audio_path

        async def paused_lookup(episode_id):
            entered.set()
            await release.wait()
            return await lookup(episode_id)

        monkeypatch.setattr(service, "audio_path", paused_lookup)
        removal = asyncio.create_task(service.remove_download(episode["id"]))
        await asyncio.wait_for(entered.wait(), 5)
        edit = asyncio.create_task(service.set_rules(identifier, PodcastRules.parse(RULES)))
        # Removal holds the subscription lock and still needs a ready check.
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(asyncio.gather(removal, edit), 5.0) == [False, True]


def test_preview_work_is_bounded_even_with_years_of_completed_episodes(tmp_path: Path, monkeypatch) -> None:
    store = PodcastStore(tmp_path / "subscriptions.db")
    store.initialize()
    feed = _feed(*(_episode(i, f"Neu {i}") for i in range(25)))
    identifier = store.add("https://a.example/feed", feed, auto_process=False)
    steps = 0
    connect = sqlite3.connect

    def count_step():
        nonlocal steps
        steps += 1
        return 0

    def measured_connection(path, **kwargs):
        assert path.endswith("?mode=ro") and kwargs["uri"]
        connection = connect(path, **kwargs)
        connection.set_progress_handler(count_step, 1)
        return connection

    monkeypatch.setattr(sqlite3, "connect", measured_connection)
    before = store.preview_rules(identifier, PodcastRules())
    assert len(before) == 20
    baseline = steps
    with closing(connect(store.path)) as con, con:
        con.executemany(
            """INSERT INTO episodes (
                id,subscription_id,guid,title,description,media_url,extension,published_at,discovered_at,updated_at,status
            ) VALUES (?1,?2,?1,'Old','',?1,'.mp3','','','','completed')""",
            ((f"{i:032x}", identifier) for i in range(2000)),
        )
    steps = 0
    assert store.preview_rules(identifier, PodcastRules()) == before
    # Compare SQLite operations without making machine speed a pass condition.
    assert steps < baseline * 2
