"""Atomic subscription discovery and episode ownership in a separate local database."""

from __future__ import annotations

import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, NamedTuple

from src.podcasts.feeds import PodcastError, PodcastFeed
from src.runtime.paths import database_path

# A ready episode is unread until its transcript is opened or its audio played.
_UNREAD = "status='completed' AND read_at='' AND played_at=''"
_NEEDS_ATTENTION = f"(seen_at='' OR ({_UNREAD}))"
MAX_SEEN_BATCH = 200


def _search_key(value: str) -> str:
    # SQLite's built-in lower() and NOCASE only fold ASCII.
    return unicodedata.normalize("NFC", value).casefold()


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def subscription_identifier(feed_url: str) -> str:
    """Stable ID of a normalized feed URL; directory search results share it."""
    return sha256(feed_url.encode()).hexdigest()[:32]


class RefreshResult(NamedTuple):
    queued: int
    discovered: int


class PodcastStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    id TEXT PRIMARY KEY, feed_url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                    author TEXT NOT NULL, description TEXT NOT NULL, website_url TEXT NOT NULL,
                    auto_process INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                    last_checked_at TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                    artwork_url TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS episodes (
                    id TEXT PRIMARY KEY, subscription_id TEXT NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
                    guid TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL,
                    media_url TEXT NOT NULL, extension TEXT NOT NULL, published_at TEXT NOT NULL,
                    duration_seconds INTEGER, discovered_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'available',
                    transcript_id TEXT NOT NULL DEFAULT '', downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    download_only INTEGER NOT NULL DEFAULT 0,
                    error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
                    seen_at TEXT NOT NULL DEFAULT '', read_at TEXT NOT NULL DEFAULT '',
                    played_at TEXT NOT NULL DEFAULT '',
                    UNIQUE(subscription_id, guid), UNIQUE(subscription_id, media_url)
                );
                CREATE INDEX IF NOT EXISTS podcast_episode_queue ON episodes(status, discovered_at);
                CREATE INDEX IF NOT EXISTS podcast_episode_transcript ON episodes(transcript_id);
                CREATE INDEX IF NOT EXISTS podcast_episode_subscription ON episodes(subscription_id, published_at DESC);
            """)
            # Cover artwork is additive: older subscriptions start without one
            # and receive it from their next successful feed refresh.
            subscription_columns = {row["name"] for row in con.execute("PRAGMA table_info(subscriptions)")}
            if "artwork_url" not in subscription_columns:
                con.execute("ALTER TABLE subscriptions ADD COLUMN artwork_url TEXT NOT NULL DEFAULT ''")
            columns = {row["name"] for row in con.execute("PRAGMA table_info(episodes)")}
            if "download_only" not in columns:
                con.execute("ALTER TABLE episodes ADD COLUMN download_only INTEGER NOT NULL DEFAULT 0")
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
                SELECT s.*, (SELECT COUNT(*) FROM episodes e WHERE e.subscription_id=s.id) episode_count,
                (SELECT COUNT(*) FROM episodes e WHERE e.subscription_id=s.id AND e.status='completed') completed_count,
                (SELECT COUNT(*) FROM episodes e WHERE e.subscription_id=s.id AND e.seen_at='') new_count,
                (SELECT COUNT(*) FROM episodes e WHERE e.subscription_id=s.id AND {_UNREAD}) unread_count,
                (SELECT COUNT(*) FROM episodes e WHERE e.subscription_id=s.id AND {_NEEDS_ATTENTION}) attention_count
                FROM subscriptions s ORDER BY s.created_at DESC
            """)
            ]

    def subscription(self, identifier: str) -> dict[str, Any] | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM subscriptions WHERE id=?", (identifier,)).fetchone()
            return dict(row) if row else None

    def add(self, feed_url: str, feed: PodcastFeed, *, auto_process: bool) -> str:
        identifier = subscription_identifier(feed_url)
        stamp = now_iso()
        with self._connect() as con:
            existing = con.execute("SELECT id FROM subscriptions WHERE feed_url=?", (feed_url,)).fetchone()
            if existing:
                return str(existing["id"])
            if con.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] >= 100:
                raise PodcastError("The subscription limit of 100 podcasts has been reached.")
            con.execute(
                """
                INSERT INTO subscriptions
                (id,feed_url,title,author,description,website_url,auto_process,created_at,last_checked_at,artwork_url)
                VALUES (?,?,?,?,?,?,?,?,?,?)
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
            self._insert_episodes(
                con, identifier, feed, queue_limit=1 if auto_process else 0, stamp=stamp, seen_at=stamp
            )
        return identifier

    @staticmethod
    def _insert_episodes(
        con, identifier: str, feed: PodcastFeed, *, queue_limit: int, stamp: str, seen_at: str
    ) -> RefreshResult:
        queued = 0
        inserted = 0
        for episode in feed.episodes:
            episode_id = sha256(f"{identifier}\n{episode.guid}".encode()).hexdigest()[:32]
            status = "queued" if queued < queue_limit else "available"
            result = con.execute(
                """
                INSERT OR IGNORE INTO episodes
                (id,subscription_id,guid,title,description,media_url,extension,published_at,duration_seconds,discovered_at,status,updated_at,seen_at)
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
                    status,
                    stamp,
                    seen_at,
                ),
            )
            inserted += result.rowcount
            if result.rowcount and status == "queued":
                queued += 1
            if not result.rowcount:
                # Publishers may rotate signed enclosure URLs while keeping the
                # stable GUID. Keep completed episodes streamable too, without
                # changing processing state or an existing local file's suffix.
                con.execute(
                    """UPDATE OR IGNORE episodes SET title=?,description=?,media_url=?,extension=CASE WHEN downloaded_bytes=0 THEN ? ELSE extension END,
                    published_at=?,duration_seconds=? WHERE subscription_id=? AND guid=?
                    AND status IN ('available','failed','completed')""",
                    (
                        episode.title,
                        episode.description,
                        episode.media_url,
                        episode.extension,
                        episode.published_at,
                        episode.duration_seconds,
                        identifier,
                        episode.guid,
                    ),
                )
        return RefreshResult(queued=queued, discovered=inserted)

    def refresh(self, identifier: str, feed: PodcastFeed) -> RefreshResult:
        stamp = now_iso()
        with self._connect() as con:
            row = con.execute("SELECT * FROM subscriptions WHERE id=?", (identifier,)).fetchone()
            if row is None:
                return RefreshResult(queued=0, discovered=0)
            # An initial index records the full bounded feed. Missing historical
            # items newly reintroduced by a publisher never auto-queue if their date
            # predates the subscription; undated new items remain eligible.
            recent = PodcastFeed(
                feed.title,
                feed.author,
                feed.description,
                feed.website_url,
                tuple(
                    item for item in feed.episodes if not item.published_at or item.published_at >= row["created_at"]
                ),
            )
            # Episodes published since the subscription are new for the user;
            # reintroduced older items join the back catalogue as already seen.
            result = self._insert_episodes(
                con,
                identifier,
                recent,
                queue_limit=len(recent.episodes) if row["auto_process"] else 0,
                stamp=stamp,
                seen_at="",
            )
            self._insert_episodes(con, identifier, feed, queue_limit=0, stamp=stamp, seen_at=stamp)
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
            con.execute(
                """DELETE FROM episodes WHERE subscription_id=? AND status='available' AND id NOT IN
                (SELECT id FROM episodes WHERE subscription_id=? ORDER BY published_at DESC, discovered_at DESC LIMIT 200)""",
                (identifier, identifier),
            )
            return result

    def set_subscription(self, identifier: str, *, auto_process: bool) -> bool:
        with self._connect() as con:
            changed = con.execute(
                "UPDATE subscriptions SET auto_process=? WHERE id=?", (int(auto_process), identifier)
            ).rowcount
            if not auto_process:
                con.execute(
                    "UPDATE episodes SET status='available' WHERE subscription_id=? AND status='queued' AND transcript_id=''",
                    (identifier,),
                )
            return bool(changed)

    def refresh_failed(self, identifier: str, message: str) -> None:
        with self._connect() as con:
            con.execute(
                "UPDATE subscriptions SET last_checked_at=?,error=? WHERE id=?", (now_iso(), message[:300], identifier)
            )

    def remove(self, identifier: str) -> bool:
        with self._connect() as con:
            return bool(con.execute("DELETE FROM subscriptions WHERE id=?", (identifier,)).rowcount)

    def downloads(self, identifier: str) -> list[tuple[str, str]]:
        with self._connect() as con:
            return [
                (row["id"], row["extension"])
                for row in con.execute("SELECT id,extension FROM episodes WHERE subscription_id=?", (identifier,))
            ]

    def completed_episodes(self) -> list[dict[str, Any]]:
        with self._connect() as con:
            return [dict(row) for row in con.execute("SELECT * FROM episodes WHERE status='completed'")]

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
        uri = self.path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as con:
            con.row_factory = sqlite3.Row
            conditions = []
            params: dict[str, Any] = {"limit": limit, "offset": offset}
            if subscription_id is not None:
                conditions.append("e.subscription_id=:subscription")
                params["subscription"] = subscription_id
            if unread_only:
                # Seeing an episode never removes it from the unread view.
                conditions.append(_UNREAD)
            if query:
                con.create_function("podcast_casefold", 1, _search_key, deterministic=True)
                params["query"] = _search_key(query)
                conditions.append("""(e.subscription_id IN (
                    SELECT id FROM subscriptions WHERE instr(podcast_casefold(title), :query)
                ) OR instr(podcast_casefold(e.title), :query))""")
            if transcript_only:
                # An attempt ID is reserved before admission. Confirm a durable,
                # still-present text even if its subsequent summary failed.
                history = database_path()
                if not history.is_file():
                    return {"items": [], "total": 0}
                con.execute("ATTACH DATABASE ? AS history", (history.absolute().as_uri() + "?mode=ro",))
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
        with self._connect() as con:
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
        with self._connect() as con:
            return bool(
                con.execute(
                    f"UPDATE episodes SET {','.join(assignments)} WHERE id=?",
                    (*values, identifier),
                ).rowcount
            )

    def mark_subscription_read(self, subscription_id: str) -> int:
        """Mark every new or unread episode of one podcast as seen and read."""
        stamp = now_iso()
        with self._connect() as con:
            return con.execute(
                f"""UPDATE episodes SET seen_at=CASE WHEN seen_at='' THEN ? ELSE seen_at END,
                read_at=CASE WHEN {_UNREAD} THEN ? ELSE read_at END
                WHERE subscription_id=? AND {_NEEDS_ATTENTION}""",
                (stamp, stamp, subscription_id),
            ).rowcount

    def mark_transcript_read(self, transcript_id: str) -> bool:
        """Mark the episode behind an opened transcript as read."""
        stamp = now_iso()
        with self._connect() as con:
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
                "SELECT id,status,subscription_id FROM episodes WHERE transcript_id=? AND transcript_id<>'' LIMIT 1",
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
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT * FROM episodes WHERE status='queued' ORDER BY discovered_at, published_at DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE episodes SET status='downloading',error='',updated_at=? WHERE id=?", (now_iso(), row["id"])
            )
            return dict(row)

    def queue(self, identifier: str) -> bool:
        stamp = now_iso()
        with self._connect() as con:
            return bool(
                con.execute(
                    """UPDATE episodes SET
                       status='queued',error='',updated_at=?,seen_at=CASE WHEN seen_at='' THEN ? ELSE seen_at END
                       WHERE id=? AND status IN ('available','failed')""",
                    (stamp, stamp, identifier),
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
        with self._connect() as con:
            con.execute(
                """UPDATE episodes SET status=?,transcript_id=COALESCE(?,transcript_id),
                downloaded_bytes=COALESCE(?,downloaded_bytes),error=?,updated_at=? WHERE id=?""",
                (status, transcript_id, downloaded_bytes, error[:300], now_iso(), identifier),
            )

    def clear_completed_download(self, identifier: str) -> bool:
        with self._connect() as con:
            return bool(
                con.execute(
                    "UPDATE episodes SET downloaded_bytes=0,updated_at=? WHERE id=? AND status='completed'",
                    (now_iso(), identifier),
                ).rowcount
            )

    def active_count(self) -> int:
        with self._connect() as con:
            return int(
                con.execute(
                    "SELECT COUNT(*) FROM episodes WHERE status IN ('queued','downloading','admitting','transcribing','summarizing')"
                ).fetchone()[0]
            )
