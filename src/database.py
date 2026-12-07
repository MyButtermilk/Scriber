"""
Local SQLite database for persisting transcripts.
"""

import atexit
import re
import sqlite3
import threading
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from loguru import logger

from src.runtime.paths import database_path
from src.runtime.sqlite_guard import GuardedConnection
from src.summary_html import summary_visible_text

_DB_PATH = database_path()

# Thread-local storage for database connections
# Each thread gets its own connection to avoid repeated open/close overhead
_thread_local = threading.local()
_all_connections: list[sqlite3.Connection] = []
_connections_lock = threading.Lock()
_connection_generation = 0
_FTS_TOKEN_RE = re.compile(r"\w+(?:-\w+)*", re.UNICODE)


def _compute_preview(text: str, max_words: int = 16) -> str:
    words: list[str] = []
    has_more = False
    for match in re.finditer(r"\S+", text or ""):
        if len(words) < max_words:
            words.append(match.group(0))
        else:
            has_more = True
            break
    if not words:
        return ""
    preview = " ".join(words[:max_words])
    if has_more:
        preview += "..."
    return preview


def _build_fts_query(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall((query or "").lower())
    if not tokens:
        return ""
    # Quote every token so hyphens and other FTS operators are treated as
    # searchable text. The regex excludes quotes, keeping this expression safe.
    terms = [f'"{token}"*' if len(token) >= 2 else f'"{token}"' for token in tokens[:8]]
    return " AND ".join(terms)


def _sync_fts_row(conn: sqlite3.Connection, transcript_id: str) -> None:
    # The parent write already owns the transaction's writer lock. Compare the
    # actual indexed projection, so progress-only writes do not tokenize the
    # entire transcript again. Missing/stale rows still take the repair path.
    if conn.execute(
        """
        SELECT 1 FROM transcripts t
        JOIN transcripts_fts f ON f.rowid = t.rowid
        WHERE t.id = ? AND f.id IS t.id AND f.title IS t.title
          AND f.content IS t.content AND f.channel IS t.channel
          AND f.summary IS scriber_summary_text(t.summary, t.summary_format)
        """,
        (transcript_id,),
    ).fetchone():
        return
    # init_database repairs legacy rowid drift before any controller writes.
    # FTS5's id column is UNINDEXED: deleting by that value reads every stored
    # document. The shared rowid permits one indexed parent lookup and one FTS row.
    conn.execute(
        "DELETE FROM transcripts_fts WHERE rowid = (SELECT rowid FROM transcripts WHERE id = ?)",
        (transcript_id,),
    )
    conn.execute(
        """
        INSERT INTO transcripts_fts(rowid, id, title, content, summary, channel)
        SELECT rowid, id, title, content,
               scriber_summary_text(summary, summary_format), channel
        FROM transcripts
        WHERE id = ?
        """,
        (transcript_id,),
    )


def _get_connection() -> sqlite3.Connection:
    """Get or create a thread-local database connection.

    SQLite connections are not thread-safe, so we maintain one connection
    per thread. This avoids the overhead of opening a new connection for
    every database operation (~10-50ms savings per call).
    """
    if (
        not hasattr(_thread_local, "conn")
        or _thread_local.conn is None
        or getattr(_thread_local, "connection_generation", -1) != _connection_generation
    ):
        _DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(_DB_PATH, check_same_thread=False, timeout=30.0, factory=GuardedConnection)
        conn.row_factory = sqlite3.Row
        # Enable WAL mode for better concurrent read performance
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA cache_size=-1024")
        conn.create_function(
            "scriber_summary_text",
            2,
            summary_visible_text,
            deterministic=True,
        )
        _thread_local.conn = conn
        # Track all connections for cleanup on exit
        with _connections_lock:
            _all_connections.append(conn)
            _thread_local.connection_generation = _connection_generation
        logger.debug(f"Created new database connection for thread {threading.current_thread().name}")
    return _thread_local.conn


def _close_all_connections():
    """Close all database connections on application exit."""
    global _connection_generation
    with _connections_lock:
        for conn in _all_connections:
            try:
                conn.close()
            except Exception as exc:
                logger.debug("Database connection cleanup failed: {}", type(exc).__name__)
        _all_connections.clear()
        _connection_generation += 1
    # Allow the current thread to lazily open a fresh connection after an
    # explicit cleanup (for example an embedded backend restart).
    _thread_local.conn = None
    _thread_local.connection_generation = _connection_generation
    # Avoid logging during interpreter shutdown; sinks may already be closed.


# Register cleanup on interpreter exit
atexit.register(_close_all_connections)


def _ensure_history_indexes(conn: sqlite3.Connection) -> None:
    # Include the pagination tie-breaker and status filter. COUNT can then use
    # the small covering index without reading transcript/summary payload pages.
    indexes = {
        "idx_transcripts_created_at": (("created_at", 1), ("id", 1), ("status", 0)),
        "idx_transcripts_type_created_at": (("type", 0), ("created_at", 1), ("id", 1), ("status", 0)),
    }
    for name, columns in indexes.items():
        existing = tuple(
            (row["name"], row["desc"]) for row in conn.execute(f"PRAGMA index_xinfo({name})") if row["key"]
        )
        if existing == columns:
            continue
        # These names are app-owned constants. Replace the legacy index once,
        # in the schema transaction; do not retain redundant write-time indexes.
        conn.execute(f"DROP INDEX IF EXISTS {name}")
        definition = ", ".join(f"{column} {'DESC' if descending else 'ASC'}" for column, descending in columns)
        conn.execute(f"CREATE INDEX {name} ON transcripts({definition})")


def init_database() -> None:
    """Initialize the database schema."""
    with _get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS transcripts (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                date TEXT NOT NULL,
                duration TEXT NOT NULL,
                status TEXT NOT NULL,
                type TEXT NOT NULL,
                language TEXT NOT NULL,
                step TEXT DEFAULT '',
                source_url TEXT DEFAULT '',
                channel TEXT DEFAULT '',
                thumbnail_url TEXT DEFAULT '',
                content TEXT DEFAULT '',
                preview TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                summary TEXT DEFAULT '',
                summary_format TEXT DEFAULT 'markdown',
                summary_status TEXT DEFAULT 'idle',
                summary_error TEXT DEFAULT '',
                summary_updated_at TEXT DEFAULT ''
            )
        """)
        # Migration: add columns for existing databases.
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(transcripts)").fetchall()}
        if "preview" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN preview TEXT DEFAULT ''")
        if "summary_status" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN summary_status TEXT DEFAULT 'idle'")
        if "summary_error" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN summary_error TEXT DEFAULT ''")
        if "summary_updated_at" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN summary_updated_at TEXT DEFAULT ''")
        if "summary_format" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN summary_format TEXT DEFAULT 'markdown'")
        conn.execute(
            """
            UPDATE transcripts
            SET summary_format = 'markdown'
            WHERE COALESCE(summary_format, '') = ''
            """
        )
        conn.execute(
            """
            UPDATE transcripts
            SET summary_status = 'completed',
                summary_error = '',
                summary_updated_at = CASE
                    WHEN COALESCE(summary_updated_at, '') = '' THEN updated_at
                    ELSE summary_updated_at
                END
            WHERE COALESCE(summary, '') <> ''
              AND COALESCE(summary_status, 'idle') IN ('', 'idle')
            """
        )

        _ensure_history_indexes(conn)
        # Full-text index for fast transcript search.
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS transcripts_fts USING fts5(
                id UNINDEXED,
                title,
                content,
                summary,
                channel
            )
            """
        )
        # Keep FTS in sync if needed.
        total_rows = conn.execute("SELECT COUNT(*) AS c FROM transcripts").fetchone()["c"]
        total_fts = conn.execute("SELECT COUNT(*) AS c FROM transcripts_fts").fetchone()["c"]
        fts_missing_row = conn.execute(
            """
            SELECT 1
            FROM transcripts t
            LEFT JOIN transcripts_fts f ON f.rowid = t.rowid AND f.id = t.id
            WHERE f.rowid IS NULL
            LIMIT 1
            """
        ).fetchone()
        fts_orphan_row = conn.execute(
            """
            SELECT 1
            FROM transcripts_fts f
            LEFT JOIN transcripts t ON t.rowid = f.rowid AND t.id = f.id
            WHERE t.rowid IS NULL
            LIMIT 1
            """
        ).fetchone()
        fts_content_mismatch = conn.execute(
            """
            SELECT 1
            FROM transcripts t
            JOIN transcripts_fts f ON f.rowid = t.rowid AND f.id = t.id
            WHERE COALESCE(f.summary, '') <>
                  scriber_summary_text(t.summary, t.summary_format)
            LIMIT 1
            """
        ).fetchone()
        if (
            total_rows != total_fts
            or fts_missing_row is not None
            or fts_orphan_row is not None
            or fts_content_mismatch is not None
        ):
            conn.execute("DELETE FROM transcripts_fts")
            conn.execute(
                """
                INSERT INTO transcripts_fts(rowid, id, title, content, summary, channel)
                SELECT rowid, id, title, content,
                       scriber_summary_text(summary, summary_format), channel
                FROM transcripts
                """
            )
        conn.commit()
    logger.info(f"Database initialized at {_DB_PATH}")


def save_transcript(record: Any) -> None:
    """Save or update a transcript record."""
    try:
        data = dict(record) if isinstance(record, dict) else record.to_public(include_content=True)
        preview = data.get("preview", "") or _compute_preview(data.get("content", ""))
        summary = str(data.get("summary", "") or "")
        summary_format = str(data.get("summaryFormat", "") or "").strip().lower()
        if summary_format not in {"html", "markdown"}:
            summary_format = "markdown"
        # Map camelCase to snake_case for database
        with _get_connection() as conn:
            conn.execute(
                """
                INSERT INTO transcripts
                (id, title, date, duration, status, type, language, step,
                 source_url, channel, thumbnail_url, content, preview, created_at, updated_at,
                 summary, summary_format, summary_status, summary_error, summary_updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    date = excluded.date,
                    duration = excluded.duration,
                    status = excluded.status,
                    type = excluded.type,
                    language = excluded.language,
                    step = excluded.step,
                    source_url = excluded.source_url,
                    channel = excluded.channel,
                    thumbnail_url = excluded.thumbnail_url,
                    content = excluded.content,
                    preview = excluded.preview,
                    created_at = excluded.created_at,
                    updated_at = excluded.updated_at,
                    summary = excluded.summary,
                    summary_format = excluded.summary_format,
                    summary_status = excluded.summary_status,
                    summary_error = excluded.summary_error,
                    summary_updated_at = excluded.summary_updated_at
            """,
                (
                    data.get("id"),
                    data.get("title", ""),
                    data.get("date", ""),
                    data.get("duration", ""),
                    data.get("status", ""),
                    data.get("type", ""),
                    data.get("language", ""),
                    data.get("step", ""),
                    data.get("sourceUrl", ""),
                    data.get("channel", ""),
                    data.get("thumbnailUrl", ""),
                    data.get("content", ""),
                    preview,
                    data.get("createdAt", datetime.now().isoformat()),
                    data.get("updatedAt", datetime.now().isoformat()),
                    summary,
                    summary_format,
                    data.get("summaryStatus", "completed" if data.get("summary") else "idle"),
                    data.get("summaryError", ""),
                    data.get("summaryUpdatedAt", ""),
                ),
            )
            transcript_id = data.get("id", "")
            if transcript_id:
                _sync_fts_row(conn, transcript_id)
            conn.commit()
    except Exception as e:
        logger.error(f"Failed to save transcript: {e}")
        raise


def save_transcript_terminal_transition(record: Any) -> bool:
    """CAS a complete active parent into one terminal state.

    A terminal winner is authoritative: an idempotent same-status call succeeds
    without rewriting it, while a conflicting winner or missing parent fails.
    Storage errors propagate.
    """

    data = dict(record) if isinstance(record, dict) else record.to_public(include_content=True)
    status = str(data.get("status", "")).strip().lower()
    if status not in {"completed", "failed", "stopped"}:
        raise ValueError("terminal transcript transition requires a terminal status")
    transcript_id = str(data.get("id", "") or "")
    if not transcript_id:
        raise ValueError("terminal transcript transition requires an id")
    preview = data.get("preview", "") or _compute_preview(data.get("content", ""))
    summary = str(data.get("summary", "") or "")
    summary_format = str(data.get("summaryFormat", "") or "").strip().lower()
    if summary_format not in {"html", "markdown"}:
        summary_format = "markdown"
    with _get_connection() as conn:
        cursor = conn.execute(
            """
            UPDATE transcripts
            SET title = ?, date = ?, duration = ?, status = ?, type = ?,
                language = ?, step = ?, source_url = ?, channel = ?,
                thumbnail_url = ?, content = ?, preview = ?, created_at = ?,
                updated_at = ?, summary = ?, summary_format = ?,
                summary_status = ?, summary_error = ?, summary_updated_at = ?
            WHERE id = ? AND status = 'processing'
            """,
            (
                data.get("title", ""),
                data.get("date", ""),
                data.get("duration", ""),
                status,
                data.get("type", ""),
                data.get("language", ""),
                data.get("step", ""),
                data.get("sourceUrl", ""),
                data.get("channel", ""),
                data.get("thumbnailUrl", ""),
                data.get("content", ""),
                preview,
                data.get("createdAt", datetime.now().isoformat()),
                data.get("updatedAt", datetime.now().isoformat()),
                summary,
                summary_format,
                data.get("summaryStatus", "completed" if summary else "idle"),
                data.get("summaryError", ""),
                data.get("summaryUpdatedAt", ""),
                transcript_id,
            ),
        )
        if int(cursor.rowcount or 0) == 1:
            _sync_fts_row(conn, transcript_id)
            conn.commit()
            return True
        row = conn.execute(
            "SELECT status FROM transcripts WHERE id = ?",
            (transcript_id,),
        ).fetchone()
        conn.rollback()
        return bool(row is not None and str(row["status"]).strip().lower() == status)


def load_all_transcripts() -> list[dict]:
    """Load all transcripts from database, newest first."""
    try:
        with _get_connection() as conn:
            cursor = conn.execute("""
                SELECT * FROM transcripts
                ORDER BY created_at DESC
            """)
            rows = cursor.fetchall()

            transcripts = []
            for row in rows:
                transcripts.append(
                    {
                        "id": row["id"],
                        "title": row["title"],
                        "date": row["date"],
                        "duration": row["duration"],
                        "status": row["status"],
                        "type": row["type"],
                        "language": row["language"],
                        "step": row["step"],
                        "sourceUrl": row["source_url"],
                        "channel": row["channel"],
                        "thumbnailUrl": row["thumbnail_url"],
                        "content": row["content"],
                        "preview": row["preview"],
                        "createdAt": row["created_at"],
                        "updatedAt": row["updated_at"],
                        "summary": row["summary"],
                        "summaryFormat": row["summary_format"] or "markdown",
                        "summaryStatus": row["summary_status"] or ("completed" if row["summary"] else "idle"),
                        "summaryError": row["summary_error"] or "",
                        "summaryUpdatedAt": row["summary_updated_at"] or "",
                    }
                )
            return transcripts
    except Exception as e:
        logger.error(f"Failed to load transcripts: {e}")
        return []


def load_transcript_metadata() -> list[dict]:
    """Load transcript metadata without content for fast list views.

    PERFORMANCE OPTIMIZATION: Excludes content and summary fields which can be
    very large. This reduces memory usage by 80-90% for large transcript lists.
    Content is loaded on-demand via get_transcript() when viewing a specific transcript.
    """
    try:
        with _get_connection() as conn:
            # Select only metadata fields, exclude content and summary
            cursor = conn.execute("""
                SELECT id, title, date, duration, status, type, language, step,
                       source_url, channel, thumbnail_url, created_at, updated_at,
                       preview, summary_format, summary_status, summary_error, summary_updated_at
                FROM transcripts
                ORDER BY created_at DESC
            """)
            rows = cursor.fetchall()

            transcripts = []
            for row in rows:
                transcripts.append(
                    {
                        "id": row["id"],
                        "title": row["title"],
                        "date": row["date"],
                        "duration": row["duration"],
                        "status": row["status"],
                        "type": row["type"],
                        "language": row["language"],
                        "step": row["step"],
                        "sourceUrl": row["source_url"],
                        "channel": row["channel"],
                        "thumbnailUrl": row["thumbnail_url"],
                        "createdAt": row["created_at"],
                        "updatedAt": row["updated_at"],
                        "summaryStatus": row["summary_status"] or "idle",
                        "summaryFormat": row["summary_format"] or "markdown",
                        "summaryError": row["summary_error"] or "",
                        "summaryUpdatedAt": row["summary_updated_at"] or "",
                        # content and summary are NOT loaded - loaded on demand
                        "content": "",
                        "summary": "",
                        # Preview text for list display (first ~100 chars)
                        "_previewText": row["preview"] or "",
                    }
                )
            return transcripts
    except Exception as e:
        logger.error(f"Failed to load transcript metadata: {e}")
        return []


def load_transcript_metadata_page(
    *,
    transcript_type: str = "",
    offset: int = 0,
    limit: int = 50,
    include_incomplete: bool = False,
    exclude_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Load one metadata page without materializing the complete history."""
    offset = max(0, int(offset))
    limit = max(0, min(100, int(limit)))
    try:
        with _get_connection() as conn:
            clauses: list[str] = []
            params: list[Any] = []
            if not include_incomplete:
                clauses.append("status NOT IN (?, ?)")
                params.extend(("processing", "recording"))
            if transcript_type:
                clauses.append("type = ?")
                params.append(transcript_type)
            excluded = tuple(
                dict.fromkeys(str(transcript_id).strip() for transcript_id in exclude_ids if str(transcript_id).strip())
            )
            if excluded:
                clauses.append(f"id NOT IN ({','.join('?' for _ in excluded)})")
                params.extend(excluded)
            where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""

            total = int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM transcripts" + where_clause,
                    params,
                ).fetchone()["c"]
            )
            rows = (
                conn.execute(
                    "SELECT id, title, date, duration, status, type, language, step, "
                    "source_url, channel, thumbnail_url, created_at, updated_at, preview, "
                    "summary_format, summary_status, summary_error, summary_updated_at "
                    "FROM transcripts" + where_clause + " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
                    [*params, limit, offset],
                ).fetchall()
                if limit > 0
                else []
            )

        items = [
            {
                "id": row["id"],
                "title": row["title"],
                "date": row["date"],
                "duration": row["duration"],
                "status": row["status"],
                "type": row["type"],
                "language": row["language"],
                "step": row["step"],
                "sourceUrl": row["source_url"],
                "channel": row["channel"],
                "thumbnailUrl": row["thumbnail_url"],
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
                "summaryStatus": row["summary_status"] or "idle",
                "summaryFormat": row["summary_format"] or "markdown",
                "summaryError": row["summary_error"] or "",
                "summaryUpdatedAt": row["summary_updated_at"] or "",
                "content": "",
                "summary": "",
                "_previewText": row["preview"] or "",
                "preview": row["preview"] or row["title"],
            }
            for row in rows
        ]
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "hasMore": offset + len(items) < total,
        }
    except Exception as exc:
        logger.error(f"Failed to load transcript metadata page: {exc}")
        return {
            "items": [],
            "total": 0,
            "offset": offset,
            "limit": limit,
            "hasMore": False,
        }


def get_transcript(transcript_id: str) -> dict | None:
    """Get a single transcript by ID."""
    try:
        with _get_connection() as conn:
            cursor = conn.execute("SELECT * FROM transcripts WHERE id = ?", (transcript_id,))
            row = cursor.fetchone()
            if row:
                return {
                    "id": row["id"],
                    "title": row["title"],
                    "date": row["date"],
                    "duration": row["duration"],
                    "status": row["status"],
                    "type": row["type"],
                    "language": row["language"],
                    "step": row["step"],
                    "sourceUrl": row["source_url"],
                    "channel": row["channel"],
                    "thumbnailUrl": row["thumbnail_url"],
                    "content": row["content"],
                    "preview": row["preview"],
                    "createdAt": row["created_at"],
                    "updatedAt": row["updated_at"],
                    "summary": row["summary"],
                    "summaryFormat": row["summary_format"] or "markdown",
                    "summaryStatus": row["summary_status"] or ("completed" if row["summary"] else "idle"),
                    "summaryError": row["summary_error"] or "",
                    "summaryUpdatedAt": row["summary_updated_at"] or "",
                }
    except Exception as e:
        logger.error(f"Failed to get transcript: {e}")
    return None


def transcript_exists_or_raise(transcript_id: str) -> bool:
    """Check exact parent existence without collapsing storage failure into absence."""
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM transcripts WHERE id = ? LIMIT 1",
            (transcript_id,),
        ).fetchone()
        return row is not None


def existing_transcript_ids(transcript_ids: list[str]) -> set[str]:
    """Return the subset of transcript IDs that already exists in SQLite."""
    ids = [value for value in dict.fromkeys(transcript_ids) if value]
    if not ids:
        return set()
    try:
        existing: set[str] = set()
        with _get_connection() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id FROM transcripts WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                existing.update(str(row["id"]) for row in rows)
        return existing
    except Exception as e:
        logger.error(f"Failed to check transcript IDs: {e}")
        return set()


def delete_transcript(transcript_id: str) -> bool:
    """Delete a transcript by ID."""
    try:
        with _get_connection() as conn:
            # Resolve the shared FTS rowid while its parent still exists.
            conn.execute(
                "DELETE FROM transcripts_fts WHERE rowid = (SELECT rowid FROM transcripts WHERE id = ?)",
                (transcript_id,),
            )
            cursor = conn.execute("DELETE FROM transcripts WHERE id = ?", (transcript_id,))
            conn.commit()
            return int(cursor.rowcount or 0) > 0
    except Exception as e:
        logger.error(f"Failed to delete transcript: {e}")
        return False


def update_transcript_summary(
    transcript_id: str,
    summary: str,
    summary_format: str = "html",
) -> bool:
    """Update just the summary field of a transcript."""
    try:
        updated_at = datetime.now().isoformat()
        normalized_format = (summary_format or "html").strip().lower()
        if normalized_format not in {"html", "markdown"}:
            normalized_format = "markdown"
        with _get_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE transcripts
                SET summary = ?,
                    summary_format = ?,
                    summary_status = 'completed',
                    summary_error = '',
                    summary_updated_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (summary, normalized_format, updated_at, updated_at, transcript_id),
            )
            _sync_fts_row(conn, transcript_id)
            conn.commit()
            return int(cursor.rowcount or 0) > 0
    except Exception as e:
        logger.error(f"Failed to update transcript summary: {e}")
        raise


def update_transcript_summary_state(
    transcript_id: str,
    *,
    status: str,
    error: str = "",
    summary: str | None = None,
    summary_format: str | None = None,
    step: str | None = None,
) -> bool:
    """Update persisted summary lifecycle state without changing transcription status."""
    try:
        updated_at = datetime.now().isoformat()
        status = status if status in {"idle", "pending", "completed", "failed"} else "idle"
        with _get_connection() as conn:
            set_parts = [
                "summary_status = ?",
                "summary_error = ?",
                "summary_updated_at = ?",
                "updated_at = ?",
            ]
            params: list[Any] = [status, error, updated_at, updated_at]
            if summary is not None:
                set_parts.insert(0, "summary = ?")
                params.insert(0, summary)
            if summary_format is not None:
                normalized_format = summary_format.strip().lower()
                if normalized_format not in {"html", "markdown"}:
                    normalized_format = "markdown"
                set_parts.append("summary_format = ?")
                params.append(normalized_format)
            if step is not None:
                set_parts.append("step = ?")
                params.append(step)
            params.append(transcript_id)
            cursor = conn.execute(
                f"UPDATE transcripts SET {', '.join(set_parts)} WHERE id = ?",
                params,
            )
            if summary is not None or summary_format is not None:
                _sync_fts_row(conn, transcript_id)
            conn.commit()
            return int(cursor.rowcount or 0) > 0
    except Exception as e:
        logger.error(f"Failed to update transcript summary state: {e}")
        raise


def search_transcript_metadata(
    query: str,
    *,
    transcript_type: str = "",
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Search transcript metadata using SQLite FTS5 with pagination."""
    offset = max(0, int(offset))
    limit = max(0, min(100, int(limit)))
    q = (query or "").strip()
    if not q:
        return {"items": [], "total": 0, "offset": offset, "limit": limit, "hasMore": False}

    try:
        with _get_connection() as conn:
            fts_q = _build_fts_query(q)
            params: list[Any] = []
            type_clause = ""
            if transcript_type:
                type_clause = " AND t.type = ? "
                params.append(transcript_type)

            if fts_q:
                total_sql = (
                    "SELECT COUNT(*) AS c FROM transcripts_fts f "
                    "JOIN transcripts t ON t.rowid = f.rowid "
                    "WHERE transcripts_fts MATCH ? " + type_clause
                )
                rows_sql = (
                    "SELECT t.id, t.title, t.date, t.duration, t.status, t.type, t.language, t.step, "
                    "t.source_url, t.channel, t.thumbnail_url, t.created_at, t.updated_at, t.preview, "
                    "t.summary_format, t.summary_status, t.summary_error, t.summary_updated_at "
                    "FROM transcripts_fts f "
                    "JOIN transcripts t ON t.rowid = f.rowid "
                    "WHERE transcripts_fts MATCH ? "
                    + type_clause
                    + "ORDER BY bm25(transcripts_fts), t.created_at DESC, t.id DESC LIMIT ? OFFSET ?"
                )
                total = conn.execute(total_sql, [fts_q, *params]).fetchone()["c"]
                rows = conn.execute(rows_sql, [fts_q, *params, limit, offset]).fetchall() if limit > 0 else []
            else:
                # Punctuation-only searches are literal substrings. LIKE would
                # interpret a searched percent sign as an SQL wildcard.
                literal = q.lower()
                # FTS stores exactly the visible-text projection computed on
                # writes. Reuse it instead of parsing every HTML summary twice
                # per keystroke/search. Preserve repair tolerance for missing or
                # mismatched legacy FTS rows with a lazy per-row fallback.
                search_from = "FROM transcripts t LEFT JOIN transcripts_fts f ON f.rowid = t.rowid AND f.id = t.id "
                search_summary = "COALESCE(f.summary, scriber_summary_text(t.summary, t.summary_format))"
                total_sql = (
                    "SELECT COUNT(*) AS c "
                    + search_from
                    + "WHERE (instr(LOWER(t.title), ?) > 0 OR instr(LOWER(t.content), ?) > 0 OR "
                    f"instr(LOWER({search_summary}), ?) > 0 OR "
                    "instr(LOWER(t.channel), ?) > 0) " + ("AND t.type = ?" if transcript_type else "")
                )
                rows_sql = (
                    "SELECT t.id, t.title, t.date, t.duration, t.status, t.type, t.language, t.step, "
                    "t.source_url, t.channel, t.thumbnail_url, t.created_at, t.updated_at, t.preview, "
                    "t.summary_format, t.summary_status, t.summary_error, t.summary_updated_at "
                    + search_from
                    + "WHERE (instr(LOWER(t.title), ?) > 0 OR instr(LOWER(t.content), ?) > 0 OR "
                    f"instr(LOWER({search_summary}), ?) > 0 OR "
                    "instr(LOWER(t.channel), ?) > 0) "
                    + ("AND t.type = ? " if transcript_type else "")
                    + "ORDER BY t.created_at DESC, t.id DESC LIMIT ? OFFSET ?"
                )
                args = [literal, literal, literal, literal]
                if transcript_type:
                    args.append(transcript_type)
                total = conn.execute(total_sql, args).fetchone()["c"]
                rows = conn.execute(rows_sql, [*args, limit, offset]).fetchall() if limit > 0 else []

            items = [
                {
                    "id": row["id"],
                    "title": row["title"],
                    "date": row["date"],
                    "duration": row["duration"],
                    "status": row["status"],
                    "type": row["type"],
                    "language": row["language"],
                    "step": row["step"],
                    "sourceUrl": row["source_url"],
                    "channel": row["channel"],
                    "thumbnailUrl": row["thumbnail_url"],
                    "createdAt": row["created_at"],
                    "updatedAt": row["updated_at"],
                    "summaryFormat": row["summary_format"] or "markdown",
                    "summaryStatus": row["summary_status"] or "idle",
                    "summaryError": row["summary_error"] or "",
                    "summaryUpdatedAt": row["summary_updated_at"] or "",
                    "content": "",
                    "summary": "",
                    "_previewText": row["preview"] or "",
                }
                for row in rows
            ]

            return {
                "items": items,
                "total": total,
                "offset": offset,
                "limit": limit,
                "hasMore": offset + len(items) < total,
            }
    except Exception as e:
        logger.error(f"Failed to search transcript metadata: {e}")
        return {"items": [], "total": 0, "offset": offset, "limit": limit, "hasMore": False}
