"""Atomic subscription discovery and episode ownership in a separate local database."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import NAMESPACE_URL, uuid5

from src.podcasts import LINKED_TRANSCRIPT_UNAVAILABLE
from src.podcasts.feeds import (
    MAX_EPISODE_TITLE,
    MAX_FEED_EPISODES,
    FeedEpisode,
    PodcastError,
    PodcastFeed,
    unsigned_enclosure,
)
from src.podcasts.rules import PodcastRules, title_key
from src.runtime.sqlite_guard import GuardedConnection, ensure_wal

# A ready episode is unread until its transcript is opened or its audio played.
_UNREAD = "status='completed' AND read_at='' AND played_at=''"
_NEEDS_ATTENTION = f"(seen_at='' OR ({_UNREAD}))"
_ACTIVE = "status IN ('queued','downloading','admitting','transcribing','summarizing')"
_RETAINED_AUDIO = "status='completed' AND downloaded_bytes<>0"
_UNFILTERED = PodcastRules()
MAX_SEEN_BATCH = 200
_RETIRED_LIMIT = 4 * MAX_FEED_EPISODES


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def subscription_identifier(feed_url: str) -> str:
    """Stable ID of a normalized feed URL; directory search results share it."""
    return sha256(feed_url.encode()).hexdigest()[:32]


def _initial_transcript_id(episode_id: str) -> str:
    return uuid5(NAMESPACE_URL, f"scriber:podcast:{episode_id}").hex


class RefreshResult(NamedTuple):
    queued: int
    discovered: int
    # False if an episode in progress kept its old address or description.
    complete: bool = True


class PodcastStore:
    def __init__(self, path: Path, *, keep_writer_open: bool = False, history_path: Path | None = None) -> None:
        self.path = path
        self._history_path = history_path
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._keep_writer_open = keep_writer_open
        self._writer: sqlite3.Connection | None = None
        self._read_local = threading.local()
        self._read_connections: list[sqlite3.Connection] = []
        self._read_generation = 0

    def _open(self, *, shared: bool = False) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path, uri=True, timeout=10, check_same_thread=not shared, factory=GuardedConnection
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _open_readonly(self) -> sqlite3.Connection:
        uri = self.path.absolute().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=10, check_same_thread=False, factory=GuardedConnection)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        key, generation_key = ("ro_conn", "ro_gen") if readonly else ("rw_conn", "rw_gen")
        cached = self._keep_writer_open
        con: sqlite3.Connection | None = getattr(self._read_local, key, None) if cached else None
        if con is None or getattr(self._read_local, generation_key, -1) != self._read_generation:
            con = self._open_readonly() if readonly else self._open(shared=cached)
            if cached:
                # A cancelled to_thread read may finish opening after close()
                # drained the cache. In that case this reader owns the handle.
                with self._read_lock:
                    cached = self._keep_writer_open
                    if cached:
                        self._read_connections.append(con)
                        setattr(self._read_local, key, con)
                        setattr(self._read_local, generation_key, self._read_generation)
                        if readonly:
                            self._read_local.attached_history = None
        try:
            with con:
                try:
                    yield con
                finally:
                    if readonly and con.in_transaction:
                        con.rollback()
        finally:
            if not cached:
                con.close()

    @contextmanager
    def _write(self, *, history_path: Path | None = None) -> Iterator[sqlite3.Connection]:
        # SQLite has one writer. Queue our workers before BEGIN instead of
        # spending SQLite's busy timeout competing with our own commits.
        with self._write_lock:
            if history_path is not None:
                # Completion and unsubscribe order their changes against File
                # deletion. Keep history off the ordinary episode writer.
                with closing(self._open()) as con, con:
                    con.execute("ATTACH DATABASE ? AS history", (history_path.absolute().as_uri() + "?mode=rw",))
                    con.execute("BEGIN IMMEDIATE")
                    yield con
                return
            if not self._keep_writer_open:
                with self._connect() as con:
                    yield con
                return
            # Keep WAL open between stages. Readers use separate snapshots.
            if self._writer is None:
                self._writer = self._open(shared=True)
            with self._writer as con:
                yield con

    def close(self) -> None:
        with self._write_lock:
            self._keep_writer_open = False
            if self._writer is not None:
                self._writer.close()
                self._writer = None
        with self._read_lock:
            for con in self._read_connections:
                with suppress(Exception):
                    con.close()
            self._read_connections.clear()
            self._read_generation += 1
        self._read_local.rw_conn = None
        self._read_local.ro_conn = None
        self._read_local.attached_history = None

    @staticmethod
    def _ensure_subscription_columns(con: sqlite3.Connection) -> None:
        # Older subscriptions keep automatic processing exactly as configured.
        columns = {row["name"] for row in con.execute("PRAGMA table_info(subscriptions)")}
        if "artwork_url" not in columns:
            con.execute("ALTER TABLE subscriptions ADD COLUMN artwork_url TEXT NOT NULL DEFAULT ''")
        if "rules_json" not in columns:
            con.execute("ALTER TABLE subscriptions ADD COLUMN rules_json TEXT NOT NULL DEFAULT '{}'")

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._write() as con:
            ensure_wal(con)
            con.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY, feed_url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                    author TEXT NOT NULL, description TEXT NOT NULL, website_url TEXT NOT NULL,
                    auto_process INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                    artwork_url TEXT NOT NULL DEFAULT '', rules_json TEXT NOT NULL DEFAULT '{}',
                    retired_through TEXT NOT NULL DEFAULT '', generation TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
                    guid TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
                    media_url TEXT NOT NULL, extension TEXT NOT NULL, published_at TEXT NOT NULL,
                    duration_seconds INTEGER, discovered_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'available',
                    transcript_id TEXT NOT NULL DEFAULT '', downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    download_only INTEGER NOT NULL DEFAULT 0, admission_pending INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
                    seen_at TEXT NOT NULL DEFAULT '', read_at TEXT NOT NULL DEFAULT '',
                    played_at TEXT NOT NULL DEFAULT '', auto_hold TEXT NOT NULL DEFAULT '',
                    UNIQUE(subscription_id, guid), UNIQUE(subscription_id, media_url)
                );
                CREATE INDEX IF NOT EXISTS podcast_episode_queue ON episodes(status, discovered_at);
                CREATE INDEX IF NOT EXISTS podcast_episode_transcript ON episodes(transcript_id);
                CREATE TABLE IF NOT EXISTS retired_episodes (
                    subscription_id TEXT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
                    id TEXT NOT NULL, published_at TEXT NOT NULL,
                    PRIMARY KEY(subscription_id, id)
                );
                -- Cover title and transcript searches without reading descriptions
                -- or media URLs. The old two-column index is its leading prefix.
                CREATE INDEX IF NOT EXISTS podcast_episode_listing
                    ON episodes(subscription_id, published_at DESC, discovered_at DESC, id DESC, transcript_id, title);
                DROP INDEX IF EXISTS podcast_episode_subscription;
            """)
            con.execute("BEGIN IMMEDIATE")
            self._ensure_subscription_columns(con)
            subscription_columns = {row["name"] for row in con.execute("PRAGMA table_info(subscriptions)")}
            if "generation" not in subscription_columns:
                con.execute("ALTER TABLE subscriptions ADD COLUMN generation TEXT NOT NULL DEFAULT ''")
            # A feed URL has a stable public id even after re-subscribing.
            # In-flight network requests must belong to this particular subscription.
            con.execute("UPDATE subscriptions SET generation=hex(randomblob(16)) WHERE generation=''")
            if "retired_through" not in subscription_columns:
                con.execute("ALTER TABLE subscriptions ADD COLUMN retired_through TEXT NOT NULL DEFAULT ''")
                # The previous 200-row catalogue could already have discarded
                # undated entries. Do not rediscover those as paid work on upgrade.
                con.execute(
                    """UPDATE subscriptions SET retired_through=max(created_at,last_checked_at)
                       WHERE EXISTS (SELECT 1 FROM episodes WHERE subscription_id=subscriptions.id
                                     LIMIT 1 OFFSET ?)""",
                    (MAX_FEED_EPISODES - 1,),
                )
            columns = {row["name"] for row in con.execute("PRAGMA table_info(episodes)")}
            if "auto_hold" not in columns:
                con.execute("ALTER TABLE episodes ADD COLUMN auto_hold TEXT NOT NULL DEFAULT ''")
                con.execute(
                    """UPDATE episodes SET auto_hold=CASE WHEN guid=media_url THEN 'uncertain_identity'
                                                          ELSE 'unknown_title' END
                       WHERE guid=media_url OR length(title)>=? OR title IN ('', 'Untitled episode')""",
                    (MAX_EPISODE_TITLE,),
                )
            if "download_only" not in columns:
                con.execute("ALTER TABLE episodes ADD COLUMN download_only INTEGER NOT NULL DEFAULT 0")
            if "admission_pending" not in columns:
                # Legacy reserved IDs cannot prove the File request never ran.
                # Reuse a linked transcript, but require a retry if it is gone.
                con.execute("ALTER TABLE episodes ADD COLUMN admission_pending INTEGER NOT NULL DEFAULT 0")
            # Episodes stored before listening state existed count as seen and
            # their finished transcripts as read; an update must not flood the
            # library with old episodes marked new.
            if "seen_at" not in columns:
                con.execute("ALTER TABLE episodes ADD COLUMN seen_at TEXT NOT NULL DEFAULT ''")
                con.execute("UPDATE episodes SET seen_at=discovered_at")
            if "read_at" not in columns:
                con.execute("ALTER TABLE episodes ADD COLUMN read_at TEXT NOT NULL DEFAULT ''")
                con.execute("UPDATE episodes SET read_at=updated_at WHERE status='completed'")
            if "played_at" not in columns:
                con.execute("ALTER TABLE episodes ADD COLUMN played_at TEXT NOT NULL DEFAULT ''")
            # Build after migrating older libraries. Polling should not read each
            # episode's large description or enclosure URL just to add up badges.
            con.execute("""CREATE INDEX IF NOT EXISTS podcast_episode_library
                           ON episodes(subscription_id, status, seen_at, read_at, played_at)""")
            con.execute(f"""CREATE INDEX IF NOT EXISTS podcast_episode_unread
                            ON episodes(status, read_at, played_at, published_at DESC, discovered_at DESC, id DESC, subscription_id)
                            WHERE {_UNREAD}""")
            con.execute(f"""CREATE INDEX IF NOT EXISTS podcast_episode_retained_audio
                            ON episodes(id) WHERE {_RETAINED_AUDIO}""")
            con.execute("""CREATE INDEX IF NOT EXISTS podcast_episode_with_transcript
                           ON episodes(published_at DESC, discovered_at DESC, id DESC, subscription_id, transcript_id)
                           WHERE transcript_id<>''""")
            # Playback now streams. Retire old audio-only requests without
            # turning them into new transcription/provider attempts.
            con.execute("UPDATE episodes SET status='completed',download_only=0,error='' WHERE download_only=1")
            # A durable transcript ID is written before provider admission. Recovery
            # first checks that ID, so shutdown never turns an uncertain upload into
            # a second automatic paid request.
            con.execute(
                "UPDATE episodes SET status='queued' WHERE status IN ('downloading','admitting','transcribing','summarizing')"
            )

    def subscriptions(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            return [
                dict(row)
                for row in con.execute(f"""
                SELECT s.*, COUNT(e.subscription_id) episode_count,
                    COUNT(*) FILTER (WHERE e.status='completed') completed_count,
                    COUNT(*) FILTER (WHERE e.seen_at='') new_count,
                    COUNT(*) FILTER (WHERE {_UNREAD}) unread_count,
                    COUNT(*) FILTER (WHERE {_NEEDS_ATTENTION}) attention_count,
                    COUNT(*) FILTER (WHERE {_ACTIVE}) active_count
                FROM subscriptions s LEFT JOIN episodes e ON e.subscription_id=s.id
                GROUP BY s.rowid ORDER BY s.created_at DESC
            """)
            ]

    def refresh_targets(self) -> list[dict[str, str]]:
        with self._connect() as con:
            return [
                dict(row)
                for row in con.execute("SELECT id,feed_url,generation FROM subscriptions ORDER BY created_at DESC")
            ]

    def subscription(self, identifier: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM subscriptions WHERE id=?", (identifier,)).fetchone()
            return dict(row) if row else None

    def add(self, feed_url: str, feed: PodcastFeed, *, auto_process: bool) -> str:
        identifier = subscription_identifier(feed_url)
        stamp = now_iso()
        with self._write() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute("SELECT id FROM subscriptions WHERE feed_url=?", (feed_url,)).fetchone()
            if existing:
                return str(existing["id"])
            if con.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] >= 100:
                raise PodcastError("The subscription limit of 100 podcasts has been reached.")
            con.execute(
                """
                INSERT INTO subscriptions
                (id,feed_url,title,author,description,website_url,auto_process,created_at,last_checked_at,artwork_url,generation)
                VALUES (?,?,?,?,?,?,?,?,?,?,hex(randomblob(16)))
            """,
                (
                    identifier,
                    feed_url,
                    feed.title,
                    feed.author,
                    feed.description,
                    feed.website_url,
                    int(auto_process),
                    stamp,
                    stamp,
                    feed.artwork_url,
                ),
            )
            # The back catalogue the user just subscribed to is not "new".
            self._insert_episodes(con, identifier, feed, auto_process=auto_process, stamp=stamp)
        return identifier

    @staticmethod
    def _signed_rotation(
        con: sqlite3.Connection, identifier: str, episode: FeedEpisode, active_urls: set[str]
    ) -> Literal["new", "renewed", "uncertain"]:
        # A query may select an entirely different file. Only compare matching
        # metadata on the exact same path, using the existing media URL index.
        source = unsigned_enclosure(episode.media_url)
        if source == episode.media_url:
            return "new"
        path = source.partition("?")[0]
        rows = con.execute(
            """SELECT id, guid, media_url, status, transcript_id, downloaded_bytes
               FROM episodes WHERE subscription_id=? AND media_url>=? AND media_url<?
                 AND title=? AND published_at=? AND duration_seconds IS ? AND guid<>?
               LIMIT ?""",
            (
                identifier,
                path + "?",
                path + "@",
                episode.title,
                episode.published_at,
                episode.duration_seconds,
                episode.guid,
                MAX_FEED_EPISODES + 1,
            ),
        ).fetchall()
        if len(rows) > MAX_FEED_EPISODES:
            return "uncertain"
        candidates = [
            row
            for row in rows
            if row["media_url"] not in active_urls and unsigned_enclosure(row["media_url"]) == source
        ]
        if not candidates:
            return "new"
        # Never rebind paid work, retained media, or a publisher GUID based
        # on similarity. Only renew an unambiguous, unprocessed URL fallback.
        renewable = [
            row
            for row in candidates
            if row["guid"] == row["media_url"]
            and row["status"] == "available"
            and not row["transcript_id"]
            and not row["downloaded_bytes"]
        ]
        if episode.guid == episode.media_url and len(renewable) == 1:
            renewed = con.execute(
                """UPDATE OR IGNORE episodes SET guid=?,media_url=?,description=?,extension=?,auto_hold='uncertain_identity'
                   WHERE id=?""",
                (episode.guid, episode.media_url, episode.description, episode.extension, renewable[0]["id"]),
            )
            if renewed.rowcount:
                return "renewed"
        return "uncertain"

    @staticmethod
    def _insert_episodes(
        con,
        identifier: str,
        feed: PodcastFeed,
        *,
        auto_process: bool,
        stamp: str,
        created_at: str | None = None,
        retired_through: str = "",
        rules: PodcastRules | None = _UNFILTERED,
    ) -> RefreshResult:
        queued = 0
        discovered = 0
        complete = True
        initial = created_at is None
        active_urls = {e.media_url for e in feed.episodes}
        for index, episode in enumerate(feed.episodes):
            hold = ""
            if not episode.has_guid:
                hold = "uncertain_identity"
            elif not episode.title_complete or len(episode.title) > MAX_EPISODE_TITLE:
                hold = "unknown_title"
            # A normal poll revisits the same bounded feed. Skip both the
            # attempted insert and the metadata/index rewrites for unchanged rows.
            if (
                not initial
                and con.execute(
                    """SELECT 1 FROM episodes WHERE subscription_id=? AND guid=?
                   AND title=? AND description=? AND media_url=? AND extension=?
                   AND published_at=? AND duration_seconds IS ? AND auto_hold IN (?, 'uncertain_identity')""",
                    (
                        identifier,
                        episode.guid,
                        episode.title,
                        episode.description,
                        episode.media_url,
                        episode.extension,
                        episode.published_at,
                        episode.duration_seconds,
                        hold,
                    ),
                ).fetchone()
            ):
                continue
            rotation = PodcastStore._signed_rotation(con, identifier, episode, active_urls)
            if rotation == "renewed":
                continue
            if rotation == "uncertain":
                hold = "uncertain_identity"
            episode_id = sha256(f"{identifier}\n{episode.guid}".encode()).hexdigest()[:32]
            result = con.execute(
                """
                INSERT OR IGNORE INTO episodes
                (id,subscription_id,guid,title,description,media_url,extension,published_at,duration_seconds,discovered_at,auto_hold,updated_at,seen_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
                (
                    episode_id,
                    identifier,
                    episode.guid,
                    episode.title,
                    episode.description,
                    episode.media_url,
                    episode.extension,
                    episode.published_at,
                    episode.duration_seconds,
                    stamp,
                    hold,
                    stamp,
                    stamp,
                ),
            )
            if not result.rowcount:
                # Publishers may rotate signed enclosure URLs while keeping the
                # stable GUID. Keep completed episodes streamable too, without
                # changing processing state or an existing local file's suffix.
                updated = con.execute(
                    """UPDATE OR IGNORE episodes SET title=?,description=?,media_url=?,extension=CASE WHEN downloaded_bytes=0 THEN ? ELSE extension END,
                    published_at=?,duration_seconds=?,
                    auto_hold=CASE WHEN auto_hold='uncertain_identity' THEN auto_hold ELSE ? END
                    WHERE subscription_id=? AND guid=?
                    AND status IN ('available','failed','completed')""",
                    (
                        episode.title,
                        episode.description,
                        episode.media_url,
                        episode.extension,
                        episode.published_at,
                        episode.duration_seconds,
                        hold,
                        identifier,
                        episode.guid,
                    ),
                )
                complete = complete and bool(updated.rowcount)
                continue

            # Only a new row may be queued. A fresh subscription is allowed
            # its first episode, never a substitute from the back catalogue.
            if rotation == "uncertain" or (initial and index):
                continue
            if created_at is not None:
                known = con.execute(
                    "SELECT 1 FROM retired_episodes WHERE subscription_id=? AND id=?", (identifier, episode_id)
                ).fetchone()
                if known or (retired_through and episode.published_at <= retired_through):
                    con.execute("UPDATE episodes SET auto_hold='uncertain_identity' WHERE id=?", (episode_id,))
                    continue
                if episode.published_at and episode.published_at < created_at:
                    continue
                discovered += 1
            eligible = (
                auto_process
                and rules is not None
                and rules.reason(episode.title, episode.duration_seconds, hold=hold) == "match"
            )
            if eligible or not initial:
                con.execute(
                    "UPDATE episodes SET status=?,seen_at=? WHERE id=?",
                    ("queued" if eligible else "available", stamp if initial else "", episode_id),
                )
                queued += int(eligible)
        return RefreshResult(queued=queued, discovered=discovered, complete=complete)

    @staticmethod
    def _retire_unlisted(con: sqlite3.Connection, identifier: str, feed: PodcastFeed, stamp: str) -> None:
        # Always keep the active feed. Date ties (especially undated feeds)
        # must not evict today's items in favour of older, unlisted episodes.
        count = con.execute(
            "SELECT count(*) FROM episodes WHERE subscription_id=? AND status='available'", (identifier,)
        ).fetchone()[0]
        if count <= MAX_FEED_EPISODES or not feed.episodes:
            return
        slots = ",".join("?" for _ in feed.episodes)
        retired = con.execute(
            f"""DELETE FROM episodes WHERE id IN (
                    SELECT id FROM episodes
                    WHERE subscription_id=? AND status='available' AND transcript_id='' AND downloaded_bytes=0
                      AND guid NOT IN ({slots}) AND media_url NOT IN ({slots})
                    ORDER BY published_at, discovered_at, id LIMIT ?
                ) RETURNING id,published_at""",
            (
                identifier,
                *(e.guid for e in feed.episodes),
                *(e.media_url for e in feed.episodes),
                count - MAX_FEED_EPISODES,
            ),
        ).fetchall()
        if not retired:
            return
        # Remember only subscription-scoped hashes and dates. Once the bounded
        # history overflows, only newer, dated episodes can prove freshness.
        con.executemany(
            "INSERT OR IGNORE INTO retired_episodes(subscription_id,id,published_at) VALUES (?,?,?)",
            ((identifier, row["id"], row["published_at"]) for row in retired),
        )
        expired = con.execute(
            """DELETE FROM retired_episodes WHERE rowid IN (
                   SELECT rowid FROM retired_episodes WHERE subscription_id=? ORDER BY rowid DESC LIMIT -1 OFFSET ?
               ) RETURNING published_at""",
            (identifier, _RETIRED_LIMIT),
        ).fetchall()
        if expired:
            cutoff = max(stamp, *(row["published_at"] for row in expired))
            con.execute(
                "UPDATE subscriptions SET retired_through=max(retired_through,?) WHERE id=?", (cutoff, identifier)
            )

    def refresh(self, identifier: str, feed: PodcastFeed, *, generation: str | None = None) -> RefreshResult:
        stamp = now_iso()
        with self._write() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM subscriptions WHERE id=?", (identifier,)).fetchone()
            if row is None or (generation is not None and row["generation"] != generation):
                return RefreshResult(queued=0, discovered=0, complete=False)
            result = self._insert_episodes(
                con,
                identifier,
                feed,
                auto_process=bool(row["auto_process"]),
                rules=PodcastRules.stored(row["rules_json"]),
                stamp=stamp,
                created_at=row["created_at"],
                retired_through=row["retired_through"],
            )
            # A feed that stops declaring artwork keeps the last known cover.
            con.execute(
                """UPDATE subscriptions SET title=?,author=?,description=?,website_url=?,last_checked_at=?,error='',
                artwork_url=CASE WHEN ?<>'' THEN ? ELSE artwork_url END WHERE id=?""",
                (
                    feed.title,
                    feed.author,
                    feed.description,
                    feed.website_url,
                    stamp,
                    feed.artwork_url,
                    feed.artwork_url,
                    identifier,
                ),
            )
            self._retire_unlisted(con, identifier, feed, stamp)
            return result

    def preview_rules(self, identifier: str, rules: PodcastRules) -> list[dict[str, Any]] | None:
        if not self.path.is_file():
            return None
        uri = self.path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as con:
            # A cold preview must not migrate the database or start recovery.
            has_hold = any(row[1] == "auto_hold" for row in con.execute("PRAGMA table_info(episodes)"))
            hold = (
                "e.auto_hold"
                if has_hold
                else (
                    f"CASE WHEN e.guid=e.media_url THEN 'uncertain_identity' "
                    f"WHEN length(e.title)>={MAX_EPISODE_TITLE} OR e.title IN ('', 'Untitled episode') "
                    "THEN 'unknown_title' ELSE '' END"
                )
            )
            rows = con.execute(
                f"""SELECT e.id, e.title, e.duration_seconds, {hold}
                   FROM subscriptions s LEFT JOIN episodes e ON e.subscription_id=s.id
                   WHERE s.id=? ORDER BY e.published_at DESC, e.discovered_at DESC, e.id DESC LIMIT 20""",
                (identifier,),
            ).fetchall()
        if not rows:
            return None
        return [
            {
                "id": episode_id,
                "title": title,
                "durationSeconds": seconds,
                "reason": rules.reason(title, seconds, hold=hold),
            }
            for episode_id, title, seconds, hold in rows
            if episode_id is not None
        ]

    def set_rules(self, identifier: str, rules: PodcastRules) -> bool:
        if not self.path.is_file():
            return False
        value = json.dumps(rules.payload(), ensure_ascii=False, separators=(",", ":"))
        with self._write() as con:
            # A cold rules edit must not run episode recovery or audio cleanup.
            self._ensure_subscription_columns(con)
            return bool(con.execute("UPDATE subscriptions SET rules_json=? WHERE id=?", (value, identifier)).rowcount)

    def set_subscription(self, identifier: str, *, auto_process: bool) -> bool:
        with self._write() as con:
            changed = con.execute(
                "UPDATE subscriptions SET auto_process=? WHERE id=?", (int(auto_process), identifier)
            ).rowcount
            if not auto_process:
                con.execute(
                    "UPDATE episodes SET status='available' WHERE subscription_id=? AND status='queued' AND transcript_id=''",
                    (identifier,),
                )
            return bool(changed)

    def refresh_unchanged(self, identifier: str, *, generation: str) -> None:
        self.refresh_failed(identifier, "", generation=generation)

    def refresh_failed(self, identifier: str, message: str, *, generation: str) -> None:
        with self._write() as con:
            con.execute(
                "UPDATE subscriptions SET last_checked_at=?,error=? WHERE id=? AND generation=?",
                (now_iso(), message[:300], identifier, generation),
            )

    def remove(self, identifier: str) -> bool:
        with self._write() as con:
            return bool(con.execute("DELETE FROM subscriptions WHERE id=?", (identifier,)).rowcount)

    def prepare_unsubscribe(self, identifier: str) -> list[tuple[str, str]]:
        """Preserve File retry identities before removing any downloads or subscription rows."""
        with self._write(history_path=self._history_path) as con:
            rows = con.execute(
                "SELECT id,extension,transcript_id FROM episodes WHERE subscription_id=?", (identifier,)
            ).fetchall()
            if self._history_path is not None:
                # Older builds kept retry IDs only in this subscription. Even
                # when the summary failed, its File must not be submitted again.
                con.executemany(
                    """INSERT INTO history.podcast_transcript_links (episode_id, transcript_id)
                       SELECT ?,id FROM history.transcripts WHERE id=? AND type='file'
                       ON CONFLICT(episode_id) DO UPDATE SET transcript_id=excluded.transcript_id""",
                    (
                        (row["id"], row["transcript_id"])
                        for row in rows
                        if row["transcript_id"] and row["transcript_id"] != _initial_transcript_id(row["id"])
                    ),
                )
            return [(row["id"], row["extension"]) for row in rows]

    def completed_audio_candidates(self, filenames: set[str]) -> list[dict[str, str]]:
        """Check retained byte counts and files renamed before the count was committed."""
        columns = "SELECT id, extension, transcript_id FROM episodes"
        with self._connect() as con:
            con.execute("BEGIN")
            # The general status index also matches and would visit every
            # completed episode even when the retained-audio index is empty.
            rows = [
                dict(row)
                for row in con.execute(f"{columns} INDEXED BY podcast_episode_retained_audio WHERE {_RETAINED_AUDIO}")
            ]
            identifiers = list({name.partition(".")[0] for name in filenames})
            for start in range(0, len(identifiers), 500):
                batch = identifiers[start : start + 500]
                placeholders = ",".join("?" * len(batch))
                # Resolve file IDs first. Combining the IN list directly with
                # the status predicate can scan all completions for several IDs.
                rows.extend(
                    dict(row)
                    for row in con.execute(
                        f"""WITH present AS MATERIALIZED (
                                SELECT id, extension, transcript_id, status, downloaded_bytes
                                FROM episodes WHERE id IN ({placeholders})
                            )
                            SELECT id, extension, transcript_id FROM present
                            WHERE status='completed' AND downloaded_bytes=0""",
                        batch,
                    )
                    if f"{row['id']}{row['extension']}" in filenames
                )
            return rows

    def episodes(
        self,
        subscription_id: str | None,
        *,
        offset: int = 0,
        limit: int = 50,
        unread_only: bool = False,
        query: str = "",
        transcript_only: bool = False,
    ) -> dict[str, Any]:
        if not self.path.is_file():
            return {"items": [], "total": 0}
        with self._connect(readonly=True) as con:
            conditions = []
            params: dict[str, Any] = {"limit": limit, "offset": offset}
            if subscription_id is not None:
                conditions.append("e.subscription_id=:subscription")
                params["subscription"] = subscription_id
            if unread_only:
                # Seeing an episode never removes it from the unread view.
                conditions.append(_UNREAD)
            if query:
                # Return one boolean per title instead of re-encoding each folded
                # title for SQLite. The search string never enters SQL or a log.
                needle = title_key(query)
                if needle.isascii():

                    def _match_title(title: str) -> bool:
                        if title.isascii():
                            return needle in title.lower()
                        return needle in title_key(title)
                else:

                    def _match_title(title: str) -> bool:
                        return needle in title_key(title)

                con.create_function("podcast_title_matches", 1, _match_title, deterministic=True)
                conditions.append("""(e.subscription_id IN (
                    SELECT id FROM subscriptions WHERE podcast_title_matches(title)
                ) OR podcast_title_matches(e.title))""")
            if transcript_only:
                # An attempt ID is reserved before admission. Confirm a durable,
                # still-present text in the same history the controller writes.
                from src import database

                history = database._DB_PATH
                if not history.is_file():
                    return {"items": [], "total": 0}
                history_uri = history.absolute().as_uri() + "?mode=ro"
                if self._keep_writer_open:
                    attached = getattr(self._read_local, "attached_history", None)
                    if attached != history_uri:
                        if attached is not None:
                            con.execute("DETACH DATABASE history")
                        con.execute("ATTACH DATABASE ? AS history", (history_uri,))
                        self._read_local.attached_history = history_uri
                else:
                    con.execute("ATTACH DATABASE ? AS history", (history_uri,))
                conditions.append("""e.transcript_id<>'' AND EXISTS (
                    SELECT 1 FROM history.transcripts t WHERE t.id=e.transcript_id
                    AND t.type='file' AND t.status='completed' AND t.step IS NOT 'Deleting'
                )""")
            if not conditions:
                raise PodcastError("Choose a podcast, enter a search term or select a filter.")
            source = "FROM episodes e JOIN subscriptions s ON s.id=e.subscription_id WHERE " + " AND ".join(conditions)
            order = "ORDER BY e.published_at DESC, e.discovered_at DESC, e.id DESC"
            # Match once on a single snapshot. Only the requested page needs
            # descriptions and media metadata. Keep the count even past the last page.
            rows = con.execute(
                f"""
                WITH matches AS MATERIALIZED (
                    SELECT e.id, e.published_at, e.discovered_at {source}
                ), page AS (
                    SELECT e.id FROM matches e {order} LIMIT :limit OFFSET :offset
                )
                SELECT e.*, counts.total FROM (SELECT COUNT(*) total FROM matches) counts
                LEFT JOIN page ON TRUE LEFT JOIN episodes e ON e.id=page.id
                {order}
                """,
                params,
            ).fetchall()
            items = [dict(row) for row in rows if row["id"] is not None]
            for item in items:
                del item["total"]
            return {"items": items, "total": rows[0]["total"]}

    def mark_seen(self, identifiers: list[str]) -> int:
        """Record that the user has seen these episodes in their list."""
        identifiers = list(dict.fromkeys(identifiers))[:MAX_SEEN_BATCH]
        if not identifiers:
            return 0
        placeholders = ",".join("?" * len(identifiers))
        with self._write() as con:
            return con.execute(
                f"UPDATE episodes SET seen_at=? WHERE seen_at='' AND id IN ({placeholders})",
                (now_iso(), *identifiers),
            ).rowcount

    def set_progress(self, identifier: str, *, read: bool | None = None, played: bool | None = None) -> bool:
        """Set or clear the read and played markers; any change also marks the episode seen."""
        stamp = now_iso()
        assignments = ["seen_at=CASE WHEN seen_at='' THEN ? ELSE seen_at END"]
        values: list[Any] = [stamp]
        for column, value in (("read_at", read), ("played_at", played)):
            if value is True:
                assignments.append(f"{column}=CASE WHEN {column}='' THEN ? ELSE {column} END")
                values.append(stamp)
            elif value is False:
                assignments.append(f"{column}=''")
        with self._write() as con:
            return bool(
                con.execute(
                    f"UPDATE episodes SET {','.join(assignments)} WHERE id=?",
                    (*values, identifier),
                ).rowcount
            )

    def mark_subscription_read(self, subscription_id: str) -> int:
        """Mark every new or unread episode of one podcast as seen and read."""
        stamp = now_iso()
        with self._write() as con:
            return con.execute(
                f"""UPDATE episodes SET seen_at=CASE WHEN seen_at='' THEN ? ELSE seen_at END,
                read_at=CASE WHEN {_UNREAD} THEN ? ELSE read_at END
                WHERE subscription_id=? AND {_NEEDS_ATTENTION}""",
                (stamp, stamp, subscription_id),
            ).rowcount

    def mark_transcript_read(self, transcript_id: str) -> bool:
        """Mark the episode behind an opened transcript as read."""
        stamp = now_iso()
        with self._write() as con:
            return bool(
                con.execute(
                    """UPDATE episodes SET seen_at=CASE WHEN seen_at='' THEN ? ELSE seen_at END,
                    read_at=CASE WHEN read_at='' THEN ? ELSE read_at END
                    WHERE transcript_id=? AND transcript_id<>'' AND (seen_at='' OR read_at='')""",
                    (stamp, stamp, transcript_id),
                ).rowcount
            )

    def episode_for_transcript(self, transcript_id: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                """SELECT id,status,subscription_id,media_url FROM episodes
                   WHERE transcript_id=? AND transcript_id<>'' LIMIT 1""",
                (transcript_id,),
            ).fetchone()
            return dict(row) if row else None

    def episode(self, identifier: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute(
                "SELECT e.*,s.title podcast_title FROM episodes e JOIN subscriptions s ON s.id=e.subscription_id WHERE e.id=?",
                (identifier,),
            ).fetchone()
            return dict(row) if row else None

    def claim(self) -> dict[str, Any] | None:
        """Return the queued snapshot with its durably reserved transcript ID."""
        with self._write() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM episodes WHERE status='queued' ORDER BY discovered_at, published_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            episode = dict(row)
            episode["resuming"] = bool(row["transcript_id"])
            initial_id = _initial_transcript_id(row["id"])
            if not episode["resuming"]:
                episode["transcript_id"] = initial_id
                episode["admission_pending"] = 1
            # A failed lookup must leave the queue untouched. An explicit
            # replacement has its own ID and cannot inherit an old result.
            if (
                self._history_path is not None
                and episode["admission_pending"]
                and episode["transcript_id"] == initial_id
            ):
                uri = self._history_path.absolute().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True, timeout=10)) as history:
                    retry = history.execute(
                        "SELECT transcript_id FROM podcast_transcript_links WHERE episode_id=?", (row["id"],)
                    ).fetchone()
                if retry:
                    episode.update(transcript_id=retry[0], resuming=True, admission_pending=0)
            con.execute(
                """UPDATE episodes SET status='downloading',transcript_id=?,admission_pending=?,
                   error='',updated_at=? WHERE id=?""",
                (episode["transcript_id"], episode["admission_pending"], now_iso(), row["id"]),
            )
            return episode

    def queue(self, identifier: str, *, new_transcript_id: str | None = None) -> bool:
        """Replace a failed attempt only if the new queue entry commits."""
        stamp = now_iso()
        with self._write() as con:
            return bool(
                con.execute(
                    """UPDATE episodes SET
                       transcript_id=COALESCE(?,transcript_id),admission_pending=?,
                       status='queued',error='',updated_at=?,seen_at=CASE WHEN seen_at='' THEN ? ELSE seen_at END
                       WHERE id=? AND status IN ('available','failed')""",
                    (new_transcript_id, new_transcript_id is not None, stamp, stamp, identifier),
                ).rowcount
            )

    def update(
        self,
        identifier: str,
        *,
        status: str,
        transcript_id: str | None = None,
        downloaded_bytes: int | None = None,
        error: str = "",
    ) -> None:
        if status not in {
            "available",
            "queued",
            "downloading",
            "admitting",
            "transcribing",
            "summarizing",
            "completed",
            "failed",
        }:
            raise ValueError("Invalid episode status")
        # A download can resume before first admission. Linking an existing
        # transcript or entering 'admitting' consumes permission to submit audio.
        keep_pending = status in {"queued", "downloading"} and transcript_id is None
        history_path = self._history_path if status == "completed" and transcript_id is not None else None
        with self._write(history_path=history_path) as con:
            if history_path is not None:
                # The history writer orders this test and the episode commit
                # against deletion, including deletion from another controller.
                saved = con.execute(
                    """SELECT 1 FROM history.transcripts t JOIN episodes e ON e.transcript_id=t.id
                       WHERE e.id=? AND t.id=? AND t.type='file' AND t.status='completed'
                       AND t.step IS NOT 'Deleting' AND TRIM(t.content)<>'' AND TRIM(t.summary)<>''""",
                    (identifier, transcript_id),
                ).fetchone()
                if saved is None:
                    raise PodcastError(LINKED_TRANSCRIPT_UNAVAILABLE)
            con.execute(
                """UPDATE episodes SET status=?,transcript_id=COALESCE(?,transcript_id),
                admission_pending=admission_pending AND ?,
                downloaded_bytes=COALESCE(?,downloaded_bytes),error=?,updated_at=? WHERE id=?""",
                (status, transcript_id, keep_pending, downloaded_bytes, error[:300], now_iso(), identifier),
            )

    def clear_completed_download(self, identifier: str) -> bool:
        with self._write() as con:
            return bool(
                con.execute(
                    "UPDATE episodes SET downloaded_bytes=0,updated_at=? WHERE id=? AND status='completed'",
                    (now_iso(), identifier),
                ).rowcount
            )

    def active_count(self) -> int:
        with self._connect() as con:
            return int(con.execute(f"SELECT COUNT(*) FROM episodes WHERE {_ACTIVE}").fetchone()[0])
