"""
Local SQLite database for persisting transcripts.
"""

import atexit
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from src.data.import_identity import (
    DuplicateCheckUnavailable,
    DuplicateImport,
    ImportAdmissionPending,
    ImportSource,
    youtube_key,
)
from src.data.job_store import ImportJobLookup, JobRecord, JobStore, import_job_active
from src.data.transcript_index import (
    sync_fts_row as _sync_fts_row,
    transcript_fts_query as _build_fts_query,
    transcript_preview,
)
from src.runtime.paths import database_path
from src.runtime.sqlite_guard import GuardedConnection, ensure_wal
from src.summary_html import SUMMARY_VISIBLE_TEXT_VERSION, summary_visible_text

_DB_PATH = database_path()

# Thread-local storage for database connections
# Each thread gets its own connection to avoid repeated open/close overhead
_thread_local = threading.local()
_all_connections: list[sqlite3.Connection] = []
_connections_lock = threading.Lock()
_connection_generation = 0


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
        ensure_wal(conn)
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA cache_size=-1024")
        conn.create_function(
            "scriber_summary_text",
            2,
            summary_visible_text,
            deterministic=True,
        )
        conn.create_function("scriber_youtube_key", 1, youtube_key, deterministic=True)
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
    # Most list columns follow the transcript body in the row. SQLite would walk
    # the body's overflow pages to reach them, so lists read this copy instead.
    # It must hold every column of _METADATA_COLUMNS.
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_transcripts_metadata ON transcripts(
            type, created_at DESC, id DESC, status, title, date, duration, language, step,
            source_url, channel, thumbnail_url, media_error, updated_at, preview,
            summary_format, summary_status, summary_error, summary_updated_at
        )
    """)


def _fts_rowids_match(conn: sqlite3.Connection) -> bool:
    total_rows = conn.execute("SELECT COUNT(*) AS c FROM transcripts").fetchone()["c"]
    # FTS5 keeps one small _docsize row per document.
    total_fts = conn.execute("SELECT COUNT(*) AS c FROM transcripts_fts_docsize").fetchone()["c"]
    if total_rows != total_fts:
        return False
    # With equal counts and every parent rowid present, no orphan can exist. The
    # covering index keeps this away from the pages that hold the transcripts.
    missing = conn.execute(
        """
        SELECT 1
        FROM transcripts t INDEXED BY idx_transcripts_created_at
        LEFT JOIN transcripts_fts_docsize f ON f.id = t.rowid
        WHERE f.id IS NULL
        LIMIT 1
        """
    ).fetchone()
    return missing is None


def _rebuild_fts(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM transcripts_fts")
    conn.execute(
        """
        INSERT INTO transcripts_fts(rowid, id, title, content, summary, channel)
        SELECT rowid, id, title, content,
               scriber_summary_text(summary, summary_format), channel
        FROM transcripts
        """
    )


def verify_search_index() -> bool:
    """Compare the stored id of every search row and repair drift.

    This reads one page per transcript, which took most of a second when the file
    was not cached. Run it after startup. Returns whether a rebuild was needed.
    """
    conn = _get_connection()
    drifted = """
        SELECT 1
        FROM transcripts t INDEXED BY idx_transcripts_created_at
        LEFT JOIN transcripts_fts f ON f.rowid = t.rowid
        WHERE f.id IS NOT t.id
        LIMIT 1
    """
    if _fts_rowids_match(conn) and conn.execute(drifted).fetchone() is None:
        return False
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # A writer may have changed the tables between the two checks.
        if _fts_rowids_match(conn) and conn.execute(drifted).fetchone() is None:
            return False
        _rebuild_fts(conn)
    logger.warning("Transcript search index was out of step and has been rebuilt")
    return True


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
                summary_updated_at TEXT DEFAULT '',
                media_error TEXT DEFAULT '',
                import_key BLOB
            )
        """)
        # A retry may have a different File ID than the episode's original
        # deterministic ID. Its private link lives only as long as that File.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS podcast_transcript_links (
                episode_id TEXT PRIMARY KEY NOT NULL,
                transcript_id TEXT NOT NULL UNIQUE REFERENCES transcripts(id) ON DELETE CASCADE
            )
        """)
        # Migration: add columns for existing databases.
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(transcripts)").fetchall()}
        if "import_key" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN import_key BLOB")
        # This private column lives and dies with the parent. The job's path and
        # checkpoint digest may identify *prepared* audio, never the original upload.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_transcripts_import_key
            ON transcripts(type, import_key, status, created_at DESC, id DESC)
            WHERE import_key IS NOT NULL OR type = 'youtube'
        """)
        conn.execute("""
            UPDATE transcripts SET import_key = scriber_youtube_key(source_url)
            WHERE type = 'youtube' AND import_key IS NULL AND source_url <> ''
        """)
        if "media_error" not in cols:
            conn.execute("ALTER TABLE transcripts ADD COLUMN media_error TEXT DEFAULT ''")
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
        # Rows from older versions still need the two updates below. These columns
        # follow the transcript body, so finding such rows by scanning would read
        # every transcript on each start. SQLite maintains the partial indexes for
        # every writer, including an older Scriber; normally they are empty.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_transcripts_legacy_summary_format
            ON transcripts(id) WHERE COALESCE(summary_format, '') = ''
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_transcripts_legacy_summary_status
            ON transcripts(id)
            WHERE COALESCE(summary, '') <> '' AND COALESCE(summary_status, 'idle') IN ('', 'idle')
        """)
        # Startup recovery looks for the few imports that never finished.
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_transcripts_unfinished
            ON transcripts(type, id) WHERE (status = 'processing' OR step = 'Deleting')
        """)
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
        # Every writer shares the parent's rowid. Compare the two rowid sets through
        # small index pages only; verify_search_index() checks the stored ids later.
        needs_fts_rebuild = not _fts_rowids_match(conn)
        # Writers keep the summary projection current. Comparing it parses the HTML
        # of every summary, so do that only once per projection version.
        conn.execute("CREATE TABLE IF NOT EXISTS search_index_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        stored_projection = conn.execute(
            "SELECT value FROM search_index_metadata WHERE key = 'summary_projection_version'"
        ).fetchone()
        projection_is_current = (
            stored_projection is not None and stored_projection["value"] == SUMMARY_VISIBLE_TEXT_VERSION
        )
        if not needs_fts_rebuild and not projection_is_current:
            fts_content_mismatch = conn.execute(
                """
                SELECT 1
                FROM transcripts t
                JOIN transcripts_fts f ON f.rowid = t.rowid AND f.id = t.id
                WHERE (COALESCE(t.summary, '') <> '' OR COALESCE(f.summary, '') <> '')
                  AND COALESCE(f.summary, '') <>
                      scriber_summary_text(t.summary, t.summary_format)
                LIMIT 1
                """
            ).fetchone()
            needs_fts_rebuild = fts_content_mismatch is not None
        if needs_fts_rebuild:
            _rebuild_fts(conn)
        if not projection_is_current:
            conn.execute(
                """INSERT INTO search_index_metadata(key, value) VALUES ('summary_projection_version', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (SUMMARY_VISIBLE_TEXT_VERSION,),
            )
        conn.commit()
    logger.info(f"Database initialized at {_DB_PATH}")


def _transcript_fields(data: dict[str, Any], status: str) -> tuple[Any, ...]:
    """The same ordered values go into an upsert and the terminal compare-and-set."""
    summary = str(data.get("summary") or "")
    summary_format = str(data.get("summaryFormat") or "").strip().lower()
    return (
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
        data.get("preview") or transcript_preview(data.get("content", "")),
        data["createdAt"] if "createdAt" in data else datetime.now().isoformat(),
        data["updatedAt"] if "updatedAt" in data else datetime.now().isoformat(),
        summary,
        summary_format if summary_format in {"html", "markdown"} else "markdown",
        data.get("summaryStatus", "completed" if summary else "idle"),
        data.get("summaryError", ""),
        data.get("summaryUpdatedAt", ""),
        data.get("mediaError", "") if status == "failed" and data.get("type") in ("file", "youtube") else "",
    )


# Match str.strip() inside SQLite so that old, blank transcripts (including
# non-breaking spaces) never require loading the transcript body into Python.
_TRANSCRIPT_WHITESPACE = (
    " \t\n\v\f\r\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


def _check_import_duplicate(
    conn: sqlite3.Connection, source: ImportSource, *, exclude_id: str = "", job_lookup: ImportJobLookup | None = None
) -> None:
    # Prefer the newest readable text over pending work. Project no bodies,
    # previews, source keys, URLs or job payloads, even for an active match.
    candidates = conn.execute(
        """
        SELECT id, type, status, COALESCE(title, '') AS title, COALESCE(date, '') AS date,
               COALESCE(duration, '') AS duration, COALESCE(created_at, '') AS createdAt, COALESCE(step, '') AS step
        FROM transcripts
        WHERE type = ? AND import_key = ? AND id <> ? AND id <> ''
          -- Older builds indexed ambiguous links. Revalidate only matching
          -- candidates so a stale key cannot identify the wrong video.
          AND (type <> 'youtube' OR import_key = scriber_youtube_key(source_url))
          AND status IN ('completed', 'processing', 'failed', 'stopped')
          AND COALESCE(step, '') NOT IN ('Deleting', 'Stopping...', 'Cancellation pending')
          AND (status <> 'completed' OR trim(content, ?) <> '')
        ORDER BY (status = 'completed') DESC, created_at DESC, id DESC
        """,
        (source.kind, source.key, exclude_id, _TRANSCRIPT_WHITESPACE),
    )
    lookup = job_lookup or partial(import_job_active, conn)
    pending = None
    # A match escapes in an exception. Its traceback may outlive this
    # transaction, so release any remaining rows and the WAL snapshot here.
    with closing(candidates):
        for row in candidates:
            if not all(isinstance(value, str) for value in row):
                raise DuplicateCheckUnavailable()
            metadata = dict(row)
            step = metadata.pop("step")
            if row["status"] != "completed":
                active = lookup(row["id"], source.kind, row["status"])
                if not active:
                    # Only a new Queued parent can precede its job. A later
                    # progress step without a job is an orphan, not a match.
                    if active is None and step == "Queued":
                        pending = metadata
                    continue
                metadata["status"] = "processing"
            raise DuplicateImport(metadata)
    if pending is not None:
        raise ImportAdmissionPending(pending)


def check_import_duplicate(source: ImportSource, *, job_lookup: ImportJobLookup | None = None) -> None:
    """Preflight before any media preparation. A failed read is never a miss."""
    try:
        with _get_connection() as conn:
            _check_import_duplicate(conn, source, job_lookup=job_lookup)
    except DuplicateImport:
        raise
    except Exception:
        raise DuplicateCheckUnavailable() from None


def _reserve_history_writer(job_path: Path, jobs: sqlite3.Connection, stack: ExitStack) -> sqlite3.Connection:
    if job_path == _DB_PATH:
        # JobStore already owns BEGIN IMMEDIATE on this database.
        return jobs
    history = stack.enter_context(_get_connection())
    history.execute("BEGIN IMMEDIATE")
    return history


@contextmanager
def dispatch_parent_guard(
    job_path: Path, jobs: sqlite3.Connection, job: JobRecord, *, transcript_id: str
) -> Iterator[bool]:
    """Keep terminal parents authoritative until the queue claim commits."""
    with ExitStack() as reservation:
        if job.transcript_id != transcript_id:
            yield False
            return
        history = _reserve_history_writer(job_path, jobs, reservation)
        row = history.execute("SELECT type, status, step FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()
        # Older admissions can have a recoverable job but no parent. A
        # checkpoint always belongs to an explicit, verified history row.
        if row is None:
            yield job.payload.get("checkpointResumeRequested") is not True
            return
        yield (
            row["type"] == job.job_type.value
            and row["step"] != "Deleting"
            and (row["status"] == "processing" or (row["status"] == "failed" and job.has_durable_result))
        )


@contextmanager
def resume_duplicate_guard(job_path: Path, jobs: sqlite3.Connection, transcript_id: str, kind: str) -> Iterator[None]:
    """Reserve history through checkpoint authorization without reading a transcript body."""
    with ExitStack() as reservation:
        try:
            history = _reserve_history_writer(job_path, jobs, reservation)
            parent = history.execute(
                """
                SELECT CASE WHEN type = 'youtube' THEN scriber_youtube_key(source_url) ELSE import_key END AS identity
                FROM transcripts WHERE id = ? AND type = ? AND status IN ('failed', 'stopped')
                  AND COALESCE(step, '') <> 'Deleting'
                """,
                (transcript_id, kind),
            ).fetchone()
            if parent is None or kind not in {"file", "youtube"}:
                raise DuplicateCheckUnavailable()
            key = parent["identity"]
            # Legacy files can lack an original-byte key. Neither a filename
            # nor the checkpoint's prepared-audio digest proves identity.
            if key is not None:
                if not isinstance(key, bytes):
                    raise DuplicateCheckUnavailable()
                source = ImportSource("youtube" if kind == "youtube" else "file", key, check_duplicates=True)
                _check_import_duplicate(
                    history, source, exclude_id=transcript_id, job_lookup=partial(import_job_active, jobs)
                )
        except ImportAdmissionPending:
            # The other controller needs the writer to settle its admission.
            raise DuplicateCheckUnavailable() from None
        except DuplicateImport:
            raise
        except Exception:
            raise DuplicateCheckUnavailable() from None
        yield


class TranscriptAlreadyExists(Exception):
    """Another admission already owns this transcript identity."""


def save_transcript(
    record: Any,
    *,
    import_source: ImportSource | None = None,
    job_lookup: ImportJobLookup | None = None,
    create_only: bool = False,
) -> None:
    """Save a record, optionally reserving a new ID without replacing an existing parent."""
    try:
        data = record if isinstance(record, dict) else record.to_public(include_content=True)
        transcript_id = data.get("id")
        fields = _transcript_fields(data, data.get("status", ""))
        if import_source is not None and import_source.kind != data.get("type"):
            raise ValueError("Media identity does not match the transcript type")
        import_key = import_source.key if import_source else None
        if data.get("type") == "youtube":
            import_key = youtube_key(data.get("sourceUrl", ""))
            if import_source is not None and import_source.key != import_key:
                raise DuplicateCheckUnavailable()
        with _get_connection() as conn:
            if import_source is not None and import_source.check_duplicates:
                if not isinstance(transcript_id, str) or not transcript_id:
                    raise DuplicateCheckUnavailable()
                # Another controller may have admitted this source during
                # preparation. Reserve the SQLite writer before the final
                # lookup and keep it through the parent insert. Ignore only
                # this exact parent on a post-commit persistence retry.
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    _check_import_duplicate(conn, import_source, exclude_id=transcript_id, job_lookup=job_lookup)
                except DuplicateImport:
                    raise
                except Exception:
                    raise DuplicateCheckUnavailable() from None
            saved = conn.execute(
                """
                INSERT INTO transcripts
                (id, title, date, duration, status, type, language, step,
                 source_url, channel, thumbnail_url, content, preview, created_at, updated_at,
                 summary, summary_format, summary_status, summary_error, summary_updated_at, media_error, import_key)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    summary_updated_at = excluded.summary_updated_at,
                    media_error = excluded.media_error,
                    import_key = CASE WHEN transcripts.type = 'file' AND excluded.type = 'file'
                                      THEN transcripts.import_key ELSE excluded.import_key END
                WHERE NOT ?
            """,
                (transcript_id, *fields, import_key, create_only),
            )
            if create_only and saved.rowcount != 1:
                raise TranscriptAlreadyExists()
            if transcript_id:
                _sync_fts_row(conn, transcript_id)
            conn.commit()
    except DuplicateImport, DuplicateCheckUnavailable, TranscriptAlreadyExists:
        raise
    except Exception as e:
        logger.error("Failed to save transcript (error_type={})", type(e).__name__)
        raise


def reopen_checkpoint_parent(
    job_path: Path,
    jobs: sqlite3.Connection,
    *,
    record: dict[str, Any],
    previous_status: str,
    previous_updated_at: str,
) -> bool:
    """Reopen only the revision selected by the user, preserving source identity."""
    with ExitStack() as stack:
        # With one database the job and parent commit together. With separate
        # stores commit history first, so an interruption still preserves work.
        history = jobs if job_path == _DB_PATH else stack.enter_context(_get_connection())
        changed = history.execute(
            """
            UPDATE transcripts SET status = 'processing', step = ?, updated_at = ?,
                content = '', preview = ?, media_error = '', summary = '', summary_format = 'markdown',
                summary_status = 'idle', summary_error = '', summary_updated_at = ''
            WHERE id = ? AND type = ? AND status = ? AND updated_at = ? AND COALESCE(step, '') <> 'Deleting'
            """,
            (
                record["step"],
                record["updatedAt"],
                record["preview"],
                record["id"],
                record["type"],
                previous_status,
                previous_updated_at,
            ),
        )
        if changed.rowcount != 1:
            return False
        _sync_fts_row(history, record["id"])
        return True


def stop_queued_parent(
    job_path: Path,
    jobs: sqlite3.Connection,
    *,
    transcript_id: str,
    kind: str,
    updated_at: str,
) -> bool:
    """Block dispatch when the queue status write failed but history is writable."""
    with ExitStack() as stack:
        history = _reserve_history_writer(job_path, jobs, stack)
        changed = history.execute(
            """
            UPDATE transcripts SET status = 'stopped', step = 'Stopped by user', updated_at = ?
            WHERE id = ? AND type = ? AND status = 'processing' AND COALESCE(step, '') <> 'Deleting'
            """,
            (updated_at, transcript_id, kind),
        )
        return changed.rowcount == 1


def save_media_control(
    job_path: Path,
    jobs: sqlite3.Connection,
    *,
    record: dict[str, Any],
    deletion_revision: str | None,
) -> bool:
    """Persist only a still-applicable control transition. Never insert an absent parent."""
    with ExitStack() as stack:
        history = _reserve_history_writer(job_path, jobs, stack)
        if deletion_revision is not None:
            # Keep complete text and summary intact even for a metadata-only
            # cache entry. A concurrent resume or edit owns its new revision.
            changed = history.execute(
                """
                UPDATE transcripts SET step = 'Deleting', updated_at = ?
                WHERE id = ? AND type = ? AND status = ? AND updated_at = ?
                    AND COALESCE(step, '') <> 'Deleting'
                """,
                (record["updatedAt"], record["id"], record["type"], record["status"], deletion_revision),
            )
            if changed.rowcount == 1:
                return True
            return (
                history.execute(
                    "SELECT 1 FROM transcripts WHERE id = ? AND step = 'Deleting' AND updated_at = ?",
                    (record["id"], record["updatedAt"]),
                ).fetchone()
                is not None
            )
        changed = history.execute(
            """
            UPDATE transcripts SET step = ?, updated_at = ?, duration = ?,
                content = '', preview = ?, media_error = '', summary = '', summary_format = 'markdown',
                summary_status = 'idle', summary_error = '', summary_updated_at = ''
            WHERE id = ? AND type = ? AND status = 'processing' AND COALESCE(step, '') <> 'Deleting'
            """,
            (
                record["step"],
                record["updatedAt"],
                record["duration"],
                record["preview"],
                record["id"],
                record["type"],
            ),
        )
        if changed.rowcount != 1:
            return False
        _sync_fts_row(history, record["id"])
        return True


def save_transcript_terminal_transition(
    record: Any,
    *,
    write_guard: Callable[[Path, sqlite3.Connection], AbstractContextManager[None]] | None = None,
) -> bool:
    """CAS a complete active parent into one terminal state.

    A terminal winner is authoritative: an idempotent same-status call succeeds
    without rewriting it, while a conflicting winner or missing parent fails.
    Storage errors propagate.
    """

    data = record if isinstance(record, dict) else record.to_public(include_content=True)
    status = str(data.get("status", "")).strip().lower()
    if status not in {"completed", "failed", "stopped"}:
        raise ValueError("terminal transcript transition requires a terminal status")
    transcript_id = str(data.get("id", "") or "")
    if not transcript_id:
        raise ValueError("terminal transcript transition requires an id")
    fields = _transcript_fields(data, status)
    with ExitStack() as reservations, _get_connection() as conn:
        if write_guard is not None:
            reservations.enter_context(write_guard(_DB_PATH, conn))
        cursor = conn.execute(
            """
            UPDATE transcripts
            SET title = ?, date = ?, duration = ?, status = ?, type = ?,
                language = ?, step = ?, source_url = ?, channel = ?,
                thumbnail_url = ?, content = ?, preview = ?, created_at = ?,
                updated_at = ?, summary = ?, summary_format = ?,
                summary_status = ?, summary_error = ?, summary_updated_at = ?, media_error = ?
            WHERE id = ? AND status = 'processing' AND COALESCE(step, '') <> 'Deleting'
            """,
            (*fields, transcript_id),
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


# The two projections share the public field names. History never reads the
# body columns, even to determine the status of an old summary.
_TRANSCRIPT_COLUMNS = """
    t.id, t.title, t.date, t.duration, t.status, t.type, t.language, t.step,
    t.source_url AS sourceUrl, t.channel, t.thumbnail_url AS thumbnailUrl,
    CASE WHEN t.status = 'failed' THEN COALESCE(t.media_error, '') ELSE '' END AS mediaError,
    t.created_at AS createdAt, t.updated_at AS updatedAt,
    COALESCE(NULLIF(t.summary_format, ''), 'markdown') AS summaryFormat,
    COALESCE(t.summary_error, '') AS summaryError,
    COALESCE(t.summary_updated_at, '') AS summaryUpdatedAt
"""
_METADATA_COLUMNS = (
    _TRANSCRIPT_COLUMNS
    + """,
    COALESCE(NULLIF(t.summary_status, ''), 'idle') AS summaryStatus,
    '' AS content, '' AS summary, COALESCE(t.preview, '') AS _previewText
"""
)
_DETAIL_COLUMNS = (
    _TRANSCRIPT_COLUMNS
    + """,
    COALESCE(NULLIF(t.summary_status, ''),
             CASE WHEN length(t.summary) > 0 THEN 'completed' ELSE 'idle' END) AS summaryStatus,
    t.content, t.summary, t.preview
"""
)


def _transcript_rows(conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
    # Resolve column names once per query. Do not change the connection's row
    # factory, which is also used by the FTS and migration code.
    cursor = conn.execute(sql, params)
    keys = [column[0] for column in cursor.description]
    cursor.row_factory = lambda _, row: dict(zip(keys, row, strict=True))
    return cursor.fetchall()


def load_interrupted_imports() -> list[dict]:
    """Metadata of file and YouTube imports left queued or half deleted by the last run."""
    try:
        with _get_connection() as conn:
            return _transcript_rows(
                conn,
                f"""
                SELECT {_METADATA_COLUMNS} FROM transcripts t INDEXED BY idx_transcripts_unfinished
                WHERE (status = 'processing' OR step = 'Deleting')
                  AND t.type IN ('file', 'youtube')
                  AND (t.step = 'Deleting' OR substr(t.step, 1, 6) = 'Queued')
                ORDER BY t.type, t.created_at DESC, t.id DESC
                """,
            )
    except Exception as exc:
        logger.error("Failed to load interrupted imports (error_type={})", type(exc).__name__)
        return []


def _metadata_page(
    matches: str, params: Sequence[Any], *, offset: int, limit: int, search: Literal["fts", "literal"] | None = None
) -> dict[str, Any]:
    """Pick the page from narrow keys, then read the list columns of those rows only.

    ``matches`` selects type, created_at, id and rank. SQL fragments are internal,
    values are bound.
    """
    offset = max(0, int(offset))
    limit = max(0, min(100, int(limit)))
    # Sort by rank only where it varies; a constant would keep SQLite from reading
    # the page in index order.
    order = "t.created_at DESC, t.id DESC"
    if search == "fts":
        order = "rank, " + order
    metadata = """
        transcripts t INDEXED BY idx_transcripts_metadata
          ON t.type = page.type AND t.created_at = page.created_at AND t.id = page.id
    """
    if search:
        # Count the same narrow hit list. An offset can overshoot, so keep
        # the count even without a page, but never return a missing parent.
        join = "LEFT JOIN" if offset else "CROSS JOIN"
        select = f"""
            WITH matched AS MATERIALIZED ({matches}),
            page AS MATERIALIZED (
                SELECT * FROM matched t ORDER BY {order} LIMIT ? OFFSET ?
            )
            SELECT {_METADATA_COLUMNS}, totals.total AS _total
            FROM (SELECT COUNT(*) AS total FROM matched) totals {join} page
            {join} {metadata}
            WHERE page.type IS NULL OR t.id IS NOT NULL
        """
    else:
        # History can stop in index order after one page and skip the count
        # for a short page. Never materialize the whole library for that case.
        select = f"""
            WITH page AS MATERIALIZED (
                {matches} ORDER BY {order} LIMIT ? OFFSET ?
            )
            SELECT {_METADATA_COLUMNS}, COALESCE(NULLIF(t.preview, ''), t.title) AS preview,
                   NULL AS _total
            FROM page CROSS JOIN {metadata}
        """
    try:
        with _get_connection() as conn:
            items = []
            total = None
            if limit:
                items = _transcript_rows(
                    conn,
                    f"{select} ORDER BY page.rank, page.created_at DESC, page.id DESC",
                    (*params, limit, offset),
                )
                for item in items:
                    total = item.pop("_total")
                if items and items[0]["id"] is None:
                    # The outer joins preserve just the total for an empty page.
                    items.clear()
            if total is None:
                # A short last page proves the total. An empty page beyond the
                # first may have overshot, so still count in that case.
                if len(items) < limit and (items or offset == 0):
                    total = offset + len(items)
                else:
                    total = conn.execute(f"SELECT COUNT(*) FROM ({matches})", params).fetchone()[0]
    except Exception as exc:
        logger.error(f"Failed to load transcript metadata page: {exc}")
        items, total = [], 0
    return {"items": items, "total": total, "offset": offset, "limit": limit, "hasMore": offset + len(items) < total}


def load_transcript_metadata_page(
    *,
    transcript_type: str = "",
    offset: int = 0,
    limit: int = 50,
    include_incomplete: bool = False,
    exclude_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Load one metadata page without materializing the complete history."""
    clauses = []
    params: list[str] = []
    if not include_incomplete:
        clauses.append("t.status NOT IN (?, ?)")
        params.extend(("processing", "recording"))
    if transcript_type:
        clauses.append("t.type = ?")
        params.append(transcript_type)
    excluded = dict.fromkeys(value for entry in exclude_ids if (value := str(entry).strip()))
    if excluded:
        clauses.append(f"t.id NOT IN ({','.join('?' for _ in excluded)})")
        params.extend(excluded)
    matches = "SELECT t.type, t.created_at, t.id, 0 AS rank FROM transcripts t"
    if clauses:
        matches += " WHERE " + " AND ".join(clauses)
    return _metadata_page(matches, params, offset=offset, limit=limit)


def pending_cancellation_revision(store: JobStore, transcript_id: str) -> tuple[str, int, str] | None:
    with _get_connection() as conn:
        return store.pending_revision_from_history(_DB_PATH, conn, transcript_id)


def get_transcript_or_raise(transcript_id: str) -> dict | None:
    """Do not confuse an inaccessible history with a confirmed absence."""
    with _get_connection() as conn:
        rows = _transcript_rows(conn, f"SELECT {_DETAIL_COLUMNS} FROM transcripts t WHERE t.id = ?", (transcript_id,))
        return rows[0] if rows else None


def get_transcript(transcript_id: str) -> dict | None:
    """Get a single transcript by ID."""
    try:
        return get_transcript_or_raise(transcript_id)
    except Exception as exc:
        logger.error("Failed to get transcript (error_type={})", type(exc).__name__)
        return None


def get_transcript_state(transcript_id: str) -> tuple[str, str] | None:
    """Read only type and status for recovery. Let storage errors propagate."""
    with _get_connection() as conn:
        row = conn.execute(
            "SELECT type, status FROM transcripts WHERE id = ? AND step IS NOT 'Deleting'",
            (transcript_id,),
        ).fetchone()
        return (row["type"], row["status"]) if row is not None else None


def get_transcript_status(transcript_id: str) -> dict[str, Any] | None:
    """Read compact transcript status metadata without loading full text or summary bodies."""
    with _get_connection() as conn:
        row = conn.execute(
            """
            SELECT
                id,
                type,
                status,
                COALESCE(step, '') AS step,
                COALESCE(updated_at, '') AS updatedAt,
                COALESCE(NULLIF(summary_format, ''), 'markdown') AS summaryFormat,
                COALESCE(NULLIF(summary_status, ''), 'idle') AS summaryStatus,
                COALESCE(summary_error, '') AS summaryError,
                COALESCE(summary_updated_at, '') AS summaryUpdatedAt,
                LENGTH(COALESCE(content, '')) AS contentLength,
                LENGTH(COALESCE(summary, '')) AS summaryLength
            FROM transcripts
            WHERE id = ? AND step IS NOT 'Deleting'
            """,
            (transcript_id,),
        ).fetchone()
        return dict(row) if row is not None else None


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
    *,
    expected_summary: tuple[str, str] | None = None,
    revision: str | None = None,
) -> bool:
    """Finish the same summary transition for a transcript outside the live cache."""
    return update_transcript_summary_state(
        transcript_id,
        status="completed",
        summary=summary,
        summary_format=summary_format or "html",
        step="Completed",
        require_completed=True,
        expected_summary=expected_summary,
        revision=revision,
    )


def update_transcript_summary_state(
    transcript_id: str,
    *,
    status: str,
    error: str = "",
    summary: str | None = None,
    summary_format: str | None = None,
    step: str | None = None,
    require_completed: bool = False,
    expected_summary: tuple[str, str] | None = None,
    revision: str | None = None,
) -> bool:
    """Compare the authorized revision at admission and the owner's pending revision at completion."""
    try:
        updated_at = revision or datetime.now().isoformat()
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
            where = "id = ?"
            if require_completed or expected_summary is not None:
                where += " AND status = 'completed' AND step IS NOT 'Deleting'"
            if expected_summary is not None:
                where += """ AND COALESCE(NULLIF(summary_status, ''), 'idle') = ?
                             AND COALESCE(summary_updated_at, '') = ?"""
                if status == "pending":
                    where += " AND TRIM(COALESCE(summary, '')) = ''"
                params.extend(expected_summary)
            cursor = conn.execute(
                f"UPDATE transcripts SET {', '.join(set_parts)} WHERE {where}",
                params,
            )
            if cursor.rowcount and (summary is not None or summary_format is not None):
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
    q = (query or "").strip()
    if not q:
        offset = max(0, int(offset))
        limit = max(0, min(100, int(limit)))
        return {"items": [], "total": 0, "offset": offset, "limit": limit, "hasMore": False}

    # Join the hits with the small key index. Looking up created_at in the table
    # would walk through the body of every matching transcript.
    keys = "transcripts t INDEXED BY idx_transcripts_type_created_at"
    fts_query = _build_fts_query(q)
    if fts_query:
        # A count-only request needs no per-document ranking.
        rank = "bm25(transcripts_fts)" if int(limit) > 0 else "0"
        matches = f"""
            WITH hits AS MATERIALIZED (
                SELECT rowid AS docid, {rank} AS rank
                FROM transcripts_fts WHERE transcripts_fts MATCH ?
            )
            SELECT t.type, t.created_at, t.id, hits.rank
            FROM {keys} CROSS JOIN hits ON hits.docid = t.rowid
            WHERE TRUE
        """
        params = [fts_query]
    else:
        # A rowid lookup through the FTS5 virtual table runs a separate SELECT
        # per transcript. Join its content table directly for literal searches.
        # c0..c4 follow the declared column order of transcripts_fts. Only a
        # missing or mismatched projection needs the original transcript.
        # Check short fields before scanning the body. Byte offsets suffice
        # for UTF-8 containment. In UTF-16 the same bytes can straddle code
        # units, so keep text matching when an ASCII character takes two bytes.
        matches = f"""
            SELECT t.type, t.created_at, t.id, 0 AS rank
            FROM {keys} LEFT JOIN (
                SELECT id AS docid, c0 AS id, c1 AS title, c2 AS content, c3 AS summary, c4 AS channel
                FROM transcripts_fts_content
            ) f ON f.docid = t.rowid AND f.id = t.id
            WHERE CASE
                WHEN f.docid IS NULL THEN
                    instr(t.title, ?1) OR instr(t.content, ?1) OR
                    instr(scriber_summary_text(t.summary, t.summary_format), ?1) OR instr(t.channel, ?1)
                WHEN instr(f.title, ?1) OR instr(f.summary, ?1) OR instr(f.channel, ?1) THEN 1
                WHEN length(CAST('x' AS BLOB)) = 1 THEN instr(CAST(f.content AS BLOB), CAST(?1 AS BLOB))
                ELSE instr(f.content, ?1)
            END
        """
        params = [q]
    if transcript_type:
        matches += " AND t.type = ?"
        params.append(transcript_type)
    return _metadata_page(matches, params, offset=offset, limit=limit, search="fts" if fts_query else "literal")
