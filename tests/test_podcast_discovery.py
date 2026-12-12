"""Use real RSS parsing and SQLite admission without a network or a provider."""

import sqlite3
from dataclasses import replace
from html import escape
from pathlib import Path

import pytest

from src.podcasts import store as storage
from src.podcasts.feeds import MAX_FEED_EPISODES, FeedEpisode, PodcastFeed, parse_feed
from src.podcasts.rules import PodcastRules
from src.podcasts.store import PodcastStore

RULES = PodcastRules(("Immobilien",), ("Trailer",), 90)
URL = "https://example.com/property.xml"


@pytest.fixture
def store(tmp_path: Path) -> PodcastStore:
    db = PodcastStore(tmp_path / "synthetic.db")
    db.initialize()
    return db


def _rss(
    title: str, duration: str, *, guid: str = "first", address: str = "https://example.com/item.mp3"
) -> FeedEpisode:
    payload = f"""<rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel>
      <title>Property</title><item><title>{escape(title)}</title>
      {f"<guid>{escape(guid)}</guid>" if guid else ""}
      <itunes:duration>{duration}</itunes:duration>
      <enclosure url="{escape(address)}" type="audio/mpeg"/></item></channel></rss>"""
    return parse_feed(payload.encode()).episodes[0]


def _feed(*items: FeedEpisode) -> PodcastFeed:
    return PodcastFeed("Property", "", "", "", items)


def _catalogue(start: int) -> PodcastFeed:
    return _feed(
        *(
            FeedEpisode(str(i), f"Immobilien {i}", "", f"https://audio.example/{i}.mp3", ".mp3", "", 120)
            for i in range(start, start + MAX_FEED_EPISODES)
        )
    )


@pytest.mark.parametrize(
    "title, duration, reason",
    [
        ("IMMOBILIEN", " 90:00 ", "match"),
        ("Immobilien", "01:30:00", "match"),
        ("Immobilien", "5401", "too_long"),
        ("Immobilien", "01:30:01", "too_long"),
        ("Immobilien", "00:89:59", "unknown_duration"),
        ("Immobilien", "00:01:99", "unknown_duration"),
        ("Immobilien", "9" * 5000, "unknown_duration"),
        ("Immobilien", "10</itunes:duration><itunes:duration>6000", "unknown_duration"),
        ("Immobilien <Trailer>", "5399", "excluded"),
        ("Immobilien " + "x" * 299 + " TRAILER", "120", "unknown_title"),
        ("Immobilien " + "x" * 289, "120", "match"),
        ("", "120", "unknown_title"),
        ("Neues", "120", "no_match"),
    ],
    ids=[
        "spaces",
        "limit",
        "seconds",
        "over",
        "minutes",
        "clock",
        "huge",
        "conflict",
        "literal",
        "cut",
        "full",
        "empty",
        "no-match",
    ],
)
def test_preview_and_new_episode_admission_use_the_same_feed_evidence(store, title, duration, reason):
    item = _rss(title, duration)
    sub = store.add(URL, _feed(item), auto_process=False)
    assert store.preview_rules(sub, RULES)[0]["reason"] == reason
    store.set_rules(sub, RULES)
    store.set_subscription(sub, auto_process=True)
    new = replace(item, guid="second", media_url="https://example.com/next.mp3")
    assert store.refresh(sub, _feed(new, item)) == (int(reason == "match"), 1)
    assert store.refresh(sub, _feed(new, item)) == (0, 0)
    rows = {row["guid"]: row for row in store.episodes(sub)["items"]}
    assert rows["first"]["status"] == "available"
    if reason != "match":
        assert store.claim() is None
        assert store.queue(rows["second"]["id"])
    assert store.claim()["guid"] == "second"
    assert store.claim() is None


def test_title_terms_keep_punctuation_and_normalize_umlauts_and_whitespace(store):
    item = _rss("KO\u0308LN\u00a0&   STRASSE (100%_m²)", "10")
    sub = store.add(URL, _feed(item), auto_process=False)
    rules = PodcastRules(("Köln & Straße (100%_m²)",), (), 90)
    assert store.preview_rules(sub, rules)[0]["reason"] == "match"
    assert store.preview_rules(sub, PodcastRules(("100Xa",)))[0]["reason"] == "no_match"


def test_html_entities_inside_title_terms_are_checked_as_letters(store):
    item = _rss("Immobilien K&ouml;ln Tr&#97;iler", "120")
    assert item.title == "Immobilien Köln Trailer"
    sub = store.add(URL, _feed(item), auto_process=False)
    assert store.preview_rules(sub, RULES)[0]["reason"] == "excluded"


def test_no_guid_prevents_first_or_later_automatic_work_and_cannot_promote_the_archive(store):
    item = _rss("Immobilien", "10", guid="")
    older = _rss("Older", "30", guid="older", address="https://audio.example/old.mp3")
    sub = store.add(URL, _feed(item, older), auto_process=True)
    assert store.claim() is None
    store.set_rules(sub, RULES)
    future = _rss("Immobilien 2", "30", guid="", address="https://audio.example/new.mp3")
    assert store.refresh(sub, _feed(future, item, older)) == (0, 1)
    preview = {row["title"]: row for row in store.preview_rules(sub, RULES)}
    assert preview["Immobilien 2"]["reason"] == preview["Immobilien"]["reason"] == "uncertain_identity"
    assert store.queue(preview["Immobilien 2"]["id"])
    assert store.claim()["media_url"] == future.media_url


@pytest.mark.parametrize("guid, audio", [("one", "2.mp3"), ("two", "1.mp3")])
def test_conflicting_guid_or_enclosure_does_not_authorize_first_episode(store, guid, audio):
    payload = f"""<rss><channel><title>Property</title>
      <item><guid>one</guid><title>Immobilien</title><enclosure url="https://example.com/1.mp3"/></item>
      <item><guid>{guid}</guid><title>Trailer</title><enclosure url="https://example.com/{audio}"/></item>
    </channel></rss>"""
    sub = store.add(URL, parse_feed(payload.encode()), auto_process=True)
    assert store.claim() is None
    preview = store.preview_rules(sub, PodcastRules())
    assert len(preview) == 1 and preview[0]["reason"] == "uncertain_identity"
    assert store.queue(preview[0]["id"])


def test_unsigned_fallback_renews_only_unprocessed_media_and_keeps_real_selectors_separate(store):
    def item(signature, selector=1):
        return _rss("Immobilien", "20:00", guid="", address=f"https://example.com/s.mp3?id={selector}&sig={signature}")

    sub = store.add(URL, _feed(item(0)), auto_process=True)
    first = store.episodes(sub)["items"][0]
    for signature in (1, 2, 0, 3):
        assert store.refresh(sub, _feed(item(signature))) == (0, 0)
        assert store.episode(first["id"])["media_url"] == item(signature).media_url
    assert store.episodes(sub)["total"] == 1
    store.update(first["id"], status="completed", transcript_id="a" * 32)
    assert store.refresh(sub, _feed(item(4), item(4, 2))) == (0, 1)
    assert store.episodes(sub)["total"] == 3
    completed = store.episode(first["id"])
    assert completed["transcript_id"] == "a" * 32 and completed["media_url"] == item(3).media_url
    for signature in (5, 6):
        assert store.refresh(sub, _feed(item(signature), item(signature, 2))) == (0, 0)
        assert store.episodes(sub)["total"] == 3
    assert store.episode(first["id"]) == completed
    assert store.claim() is None


def test_changed_guid_and_rotating_signature_do_not_replay_a_previous_result(store):
    item = _rss("Immobilien", "20:00", address="https://example.com/a.mp3?sig=one")
    sub = store.add(URL, _feed(item), auto_process=False)
    previous = store.episodes(sub)["items"][0]
    store.update(previous["id"], status="completed", transcript_id="a" * 32)
    store.set_subscription(sub, auto_process=True)
    next_item = replace(item, media_url="https://example.com/a.mp3?sig=two")
    assert store.refresh(sub, _feed(next_item)) == (0, 0)
    assert store.episode(previous["id"])["media_url"] == next_item.media_url
    changed = replace(item, guid="changed", media_url="https://example.com/a.mp3?sig=three")
    assert store.refresh(sub, _feed(changed)) == (0, 0)
    assert store.claim() is None
    rows = {row["guid"]: row for row in store.episodes(sub)["items"]}
    assert rows["first"]["transcript_id"] == "a" * 32
    assert rows["changed"]["status"] == "available"
    assert rows["changed"]["transcript_id"] == ""
    assert store.queue(rows["changed"]["id"])
    assert store.claim()["media_url"] == changed.media_url


def test_distinct_episode_parameters_are_not_signatures_even_on_one_shared_media_path(store):
    sub = store.add(URL, _feed(), auto_process=False)
    store.set_rules(sub, RULES)
    store.set_subscription(sub, auto_process=True)
    feed = _feed(
        *(
            _rss("Immobilien", "01:25", guid=f"item-{i}", address=f"https://example.com/s.mp3?episode={i}&sig=x")
            for i in range(24)
        )
    )
    assert store.refresh(sub, feed) == (24, 24)
    assert store.refresh(sub, feed) == (0, 0)
    assert store.episodes(sub)["total"] == store.active_count() == 24


def test_repeated_undated_catalogue_cannot_charge_for_old_episodes(store):
    first, shifted = _catalogue(0), _catalogue(1)
    sub = store.add(URL, first, auto_process=False)
    assert store.refresh(sub, shifted) == (0, 1)
    store.set_rules(sub, RULES)
    store.set_subscription(sub, auto_process=True)
    for feed in (shifted, shifted, first, shifted):
        assert store.refresh(sub, feed) == (0, 0)
        assert store.claim() is None
        assert store.episodes(sub)["total"] == MAX_FEED_EPISODES
    assert store.refresh(sub, _catalogue(2)) == (1, 1)
    assert store.claim()["guid"] == str(MAX_FEED_EPISODES + 1)


def test_limited_retired_identity_history_falls_back_to_manual_without_losing_paid_work(store, monkeypatch):
    monkeypatch.setattr(storage, "_RETIRED_LIMIT", 4)
    sub = store.add(URL, _catalogue(0), auto_process=False)
    kept = store.episodes(sub)["items"][0]
    store.update(kept["id"], status="completed", transcript_id="b" * 32)
    store.refresh(sub, _catalogue(10))
    with store._connect() as con:
        rows = con.execute("SELECT * FROM retired_episodes").fetchall()
        assert len(rows) == 4
        assert all(len(row["id"]) == 32 and "example" not in str(dict(row)) for row in rows)
    store.set_subscription(sub, auto_process=True)
    assert store.refresh(sub, _catalogue(0)) == (0, 0)
    assert store.claim() is None
    assert store.episode(kept["id"])["transcript_id"] == "b" * 32
    later = replace(_rss("Immobilien", "110"), published_at="2099-01-01T00:00:00+00:00")
    assert store.refresh(sub, _feed(later)) == (1, 1)
    assert store.claim()["guid"] == "first"
    assert store.remove(sub)
    with store._connect() as con:
        assert con.execute("SELECT count(*) FROM retired_episodes").fetchone()[0] == 0


def test_old_library_preview_is_read_only_and_upgrade_does_not_authorize_unproved_discoveries(store):
    first = _catalogue(0)
    sub = store.add(URL, first, auto_process=False)
    exact_limit = "Immobilien " + "x" * 289
    with store._connect() as con:
        con.execute("ALTER TABLE episodes DROP COLUMN auto_hold")
        con.execute("ALTER TABLE subscriptions DROP COLUMN generation")
        con.execute("ALTER TABLE subscriptions DROP COLUMN retired_through")
        con.execute("DROP TABLE retired_episodes")
        con.execute("UPDATE episodes SET title=?, published_at='2025' WHERE guid='0'", (exact_limit,))
    assert store.preview_rules(sub, RULES)[0]["reason"] == "unknown_title"
    with store._connect() as con:
        assert "auto_hold" not in {row["name"] for row in con.execute("PRAGMA table_info(episodes)")}
    store.initialize()
    before = store.refresh_targets()
    store.initialize()
    assert store.refresh_targets() == before and before[0]["generation"]
    assert store.preview_rules(sub, RULES)[0]["reason"] == "unknown_title"
    store.set_subscription(sub, auto_process=True)
    assert store.refresh(sub, _catalogue(1)) == (0, 0)
    assert store.claim() is None
    latest = _rss("Immobilien", "10")
    confirmed = replace(latest, published_at="2099-01-01T00:00:00+00:00")
    assert store.refresh(sub, _feed(confirmed)) == (1, 1)


def test_unchanged_full_catalogue_does_not_rewrite_episodes(store, monkeypatch):
    feed = _catalogue(0)
    sub = store.add(URL, feed, auto_process=False)
    store.set_rules(sub, RULES)
    connect = sqlite3.connect
    changes = []

    def measured_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(
            lambda sql: (
                changes.append(sql.split()[0])
                if sql.lstrip().startswith(("INSERT", "UPDATE", "DELETE")) and "episodes" in sql.split()
                else None
            )
        )
        return connection

    monkeypatch.setattr(sqlite3, "connect", measured_connect)
    assert store.refresh(sub, feed) == (0, 0)
    assert changes == []
    updated = replace(feed.episodes[0], title="Immobilien updated")
    assert store.refresh(sub, _feed(updated, *feed.episodes[1:])) == (0, 0)
    assert changes.count("UPDATE") == 1
