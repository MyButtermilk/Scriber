from __future__ import annotations

import json
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger

from src.data.import_identity import youtube_key
from src.data.transcription_part_store import DurableTranscriptionCheckpoint, init_checkpoint_schema
from src.runtime.paths import database_path
from src.runtime.sqlite_guard import ThreadLocalSQLiteStore
from src.summary_html import summary_visible_text


# Keep the established ``str(member)`` representation; SQLite stores ``.value``.
class JobType(str, Enum):  # noqa: UP042
    YOUTUBE = "youtube"
    FILE = "file"


class JobStatus(str, Enum):  # noqa: UP042
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


PROVIDER_REQUEST_NOT_STARTED = "not_started"
PROVIDER_REQUEST_MAY_BE_COMMITTED = "may_be_committed"
PROVIDER_REQUEST_RESULT_DURABLE = "result_durable"
_PROVIDER_REQUEST_STATES = {
    PROVIDER_REQUEST_NOT_STARTED,
    PROVIDER_REQUEST_MAY_BE_COMMITTED,
    PROVIDER_REQUEST_RESULT_DURABLE,
}


_EXECUTION_ROUTE_FIELDS = {
    "provider",
    "providerRoute",
    "model",
    "transport",
    "language",
    "audioInputFormat",
    "audioSelectionMode",
    "audioPreparationImplementation",
    "providerAudioCapabilityId",
    "providerAudioCapabilityRevision",
    "audioInputFormatVerified",
    "customVocabularyPresent",
    "customVocabularyCount",
    "customVocabularySha256",
    "providerRegion",
    "providerEndpointSha256",
    "responseShape",
    "timestampMode",
    "diarizationMode",
    "parserId",
    "parserVersion",
}
_EXECUTION_ROUTE_TEXT_LIMIT = 160
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _safe_execution_route(route: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(route, dict) or not route:
        raise ValueError("Execution route must be a non-empty object")
    if set(route) - _EXECUTION_ROUTE_FIELDS:
        raise ValueError("Execution route contains unsupported fields")
    normalized: dict[str, Any] = {}
    for key in sorted(_EXECUTION_ROUTE_FIELDS):
        if key not in route:
            continue
        value = route[key]
        if key in {"audioInputFormatVerified", "customVocabularyPresent"}:
            if value not in {True, False, None}:
                raise ValueError("Execution route verification flag is invalid")
            normalized[key] = value
            continue
        if key == "customVocabularyCount":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError("Execution route vocabulary count is invalid")
            normalized[key] = value
            continue
        if key in {"customVocabularySha256", "providerEndpointSha256"}:
            if value is None:
                normalized[key] = None
                continue
            if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
                raise ValueError("Execution route vocabulary digest is invalid")
            normalized[key] = value
            continue
        if value is None:
            normalized[key] = None
            continue
        if not isinstance(value, str):
            raise ValueError("Execution route identifiers must be strings")
        text = value.strip()
        if len(text) > _EXECUTION_ROUTE_TEXT_LIMIT:
            raise ValueError("Execution route identifier is too long")
        if any(ord(ch) < 32 for ch in text):
            raise ValueError("Execution route identifier contains control characters")
        normalized[key] = text
    if not normalized.get("provider") or not normalized.get("model"):
        raise ValueError("Execution route requires provider and model")
    return normalized


def _safe_route_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Copy a job payload while strictly sanitizing persisted route evidence."""

    normalized = dict(payload or {})
    for key in ("plannedFallbackRoute", "executionRoute", "executedRoute"):
        if key not in normalized:
            continue
        normalized[key] = _safe_execution_route(normalized[key])
    execution = normalized.get("executionRoute")
    executed = normalized.get("executedRoute")
    if isinstance(executed, dict) and execution != executed:
        raise ValueError("Executed route must match the selected execution route")
    return normalized


def _execution_route_can_finalize(
    existing: dict[str, Any],
    candidate: dict[str, Any],
) -> bool:
    """Allow exactly one unknown-format -> exact-format refinement."""

    format_fields = {
        "audioInputFormat",
        "audioSelectionMode",
        "audioPreparationImplementation",
        "audioInputFormatVerified",
    }
    for key in set(existing) | set(candidate):
        if key in format_fields:
            continue
        if existing.get(key) != candidate.get(key):
            return False
    existing_format = existing.get("audioInputFormat")
    candidate_format = candidate.get("audioInputFormat")
    if existing_format not in {None, ""}:
        return existing == candidate
    return bool(candidate_format and candidate.get("audioInputFormatVerified") is True)


def _now_iso() -> str:
    return datetime.now().isoformat()


def _parse_iso(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        # Retry timestamps are persisted as local, timezone-naive ISO strings.
        # Normalize offset-aware inputs before comparing them with datetime.now().
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _normalize_retry_iso(value: str) -> str:
    parsed = _parse_iso(value)
    return parsed.isoformat() if parsed is not None else ""


@dataclass(frozen=True)
class JobRecord:
    id: str
    transcript_id: str
    job_type: JobType
    status: JobStatus
    payload: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    provider_request_state: str = PROVIDER_REQUEST_NOT_STARTED
    provider_request_attempt: int = 0
    next_retry_at: str = ""
    last_error: str = ""
    terminal_projection_pending: bool = False
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def is_due(self) -> bool:
        """Use the same normalized local timestamps as list_pending."""
        return self.status == JobStatus.QUEUED and (not self.next_retry_at or self.next_retry_at <= _now_iso())

    @property
    def has_durable_result(self) -> bool:
        return bool(
            self.provider_request_state == PROVIDER_REQUEST_RESULT_DURABLE
            and self.provider_request_attempt == self.attempts
            and self.provider_result_attempt_id
        )

    @property
    def provider_result_attempt_id(self) -> str:
        value = self.payload.get("providerResultAttemptId")
        text = str(value or "").strip()
        return text if re.fullmatch(r"[A-Za-z0-9._-]{1,160}", text) else ""

    def resumes_parent(self, status: str, updated_at: str) -> bool:
        """Only an unconsumed request can reopen its original terminal revision."""
        origin = self.payload.get("checkpointResumeFrom")
        return (
            self.status == JobStatus.QUEUED
            and self.payload.get("checkpointResumeRequested") is True
            and isinstance(origin, dict)
            and type(origin.get("attempt")) is int
            and origin["attempt"] == self.attempts
            and status in {"failed", "stopped"}
            and origin.get("status") == status
            and origin.get("updatedAt") == updated_at
        )

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> JobRecord:
        payload_raw = row["payload"] or "{}"
        try:
            payload = json.loads(payload_raw)
        except json.JSONDecodeError:
            payload = {}
        return cls(
            id=row["id"],
            transcript_id=row["transcript_id"],
            job_type=JobType(str(row["type"])),
            status=JobStatus(str(row["status"])),
            payload=payload if isinstance(payload, dict) else {},
            attempts=int(row["attempts"] or 0),
            provider_request_state=str(row["provider_request_state"] or PROVIDER_REQUEST_NOT_STARTED),
            provider_request_attempt=int(row["provider_request_attempt"] or 0),
            next_retry_at=row["next_retry_at"] or "",
            last_error=row["last_error"] or "",
            terminal_projection_pending=bool(row["terminal_projection_pending"]),
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


@dataclass(frozen=True)
class RunningJobSnapshot:
    """Pre-listener job ids with the precise claim and request state observed."""

    revisions: Mapping[str, tuple[int, str, str]]

    def __iter__(self) -> Iterator[str]:
        return iter(self.revisions)

    def restrict(self, ids: Iterable[str]) -> RunningJobSnapshot:
        return RunningJobSnapshot({key: self.revisions[key] for key in ids if key in self.revisions})


ImportJobLookup = Callable[[str, str, str], bool | None]


def import_job_active(conn: sqlite3.Connection, transcript_id: str, kind: str, parent_status: str) -> bool | None:
    """Return None only for a processing parent with no committed job."""
    if parent_status == "processing":
        if conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'jobs' AND type = 'table'").fetchone() is None:
            # A legacy, history-only lookup cannot disprove an active job.
            return True
        job = conn.execute(
            "SELECT status FROM jobs WHERE transcript_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (transcript_id,),
        ).fetchone()
        return None if job is None else job["status"] not in {"failed", "canceled"}

    # queue_checkpoint_resume commits before the failed/stopped parent changes
    # back to processing. Verify the newest job without loading any payload,
    # manifest or paid part text into Python.
    tables = conn.execute(
        "SELECT count(*) FROM sqlite_schema WHERE type = 'table' AND name IN ('jobs', 'transcription_checkpoints')"
    ).fetchone()
    if tables[0] != 2:
        return False
    match = conn.execute(
        """
        SELECT 1 FROM jobs j JOIN transcription_checkpoints c ON c.job_id = j.id
        WHERE j.id = (SELECT id FROM jobs WHERE transcript_id = ? ORDER BY created_at DESC, id DESC LIMIT 1)
          AND j.type = ? AND j.status IN ('queued', 'running')
          AND json_type(j.payload, '$.checkpointResumeRequested') = 'true'
        """,
        (transcript_id, kind),
    )
    return match.fetchone() is not None


class JobClaimLost(RuntimeError):
    """The job was stopped, replaced or claimed again by another worker."""


class JobStore(ThreadLocalSQLiteStore):
    """Persistence layer for resumable background jobs."""

    def __init__(self, db_path: Path | None = None):
        super().__init__(db_path or database_path())
        self._lock = threading.Lock()
        self.init_schema()

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        # A checked resume reads matching parents inside the job transaction
        # on shared stores. Never replace a function while a query is active.
        conn.create_function("scriber_youtube_key", 1, youtube_key, deterministic=True)
        conn.create_function("scriber_summary_text", 2, summary_visible_text, deterministic=True)

    def separate_import_lookup(self, history_path: Path) -> ImportJobLookup | None:
        """Shared stores must use the history transaction, including its writer reservation."""
        if self._db_path == history_path:
            return None

        def lookup(transcript_id: str, kind: str, parent_status: str) -> bool | None:
            # Read-only on this worker's connection. Never take the queue
            # writer lock while holding a history reservation.
            with self._connect() as conn:
                return import_job_active(conn, transcript_id, kind, parent_status)

        return lookup

    def init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    CREATE TABLE IF NOT EXISTS jobs (
                        id TEXT PRIMARY KEY,
                        transcript_id TEXT NOT NULL,
                        type TEXT NOT NULL,
                        status TEXT NOT NULL,
                        payload TEXT NOT NULL DEFAULT '{}',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        provider_request_state TEXT NOT NULL DEFAULT 'not_started',
                        provider_request_attempt INTEGER NOT NULL DEFAULT 0,
                        next_retry_at TEXT DEFAULT '',
                        last_error TEXT DEFAULT '',
                        terminal_projection_pending INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
            )
            conn.execute(
                """
                    CREATE INDEX IF NOT EXISTS idx_jobs_status_created_at
                    ON jobs(status, created_at DESC)
                    """
            )
            conn.execute(
                """
                    CREATE INDEX IF NOT EXISTS idx_jobs_transcript_latest
                    ON jobs(transcript_id, created_at DESC, id DESC)
                    """
            )
            conn.execute("DROP INDEX IF EXISTS idx_jobs_transcript_id")
            columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            provider_state_added = "provider_request_state" not in columns
            provider_attempt_added = "provider_request_attempt" not in columns
            terminal_projection_added = "terminal_projection_pending" not in columns
            if provider_state_added:
                conn.execute("ALTER TABLE jobs ADD COLUMN provider_request_state TEXT NOT NULL DEFAULT 'not_started'")
            if provider_attempt_added:
                conn.execute("ALTER TABLE jobs ADD COLUMN provider_request_attempt INTEGER NOT NULL DEFAULT 0")
            if terminal_projection_added:
                conn.execute("ALTER TABLE jobs ADD COLUMN terminal_projection_pending INTEGER NOT NULL DEFAULT 0")
            if provider_state_added or provider_attempt_added:
                # A pre-migration RUNNING row may already have crossed a
                # billable remote boundary.  There is no durable evidence
                # that it was still pre-request, so bind it to its current
                # attempt and force startup reconciliation instead of
                # replaying it automatically.
                conn.execute(
                    """
                        UPDATE jobs
                        SET provider_request_state = ?,
                            provider_request_attempt = attempts
                        WHERE status = ? AND attempts > 0
                        """,
                    (
                        PROVIDER_REQUEST_MAY_BE_COMMITTED,
                        JobStatus.RUNNING.value,
                    ),
                )
                # A legacy queued retry with attempts > 0 is equally
                # ambiguous: an older worker may have queued it after a
                # timeout that occurred after provider acceptance.  There
                # is no exact attempt binding to recover, so fail it closed
                # instead of letting ``mark_running`` erase the fence.
                conn.execute(
                    """
                        UPDATE jobs
                        SET status = ?, provider_request_state = ?,
                            provider_request_attempt = attempts,
                            next_retry_at = '',
                            last_error = ?
                        WHERE status = ? AND attempts > 0
                        """,
                    (
                        JobStatus.FAILED.value,
                        PROVIDER_REQUEST_MAY_BE_COMMITTED,
                        "Provider request outcome is unknown after upgrade; automatic replay was disabled.",
                        JobStatus.QUEUED.value,
                    ),
                )
            if terminal_projection_added:
                # Legacy terminal rows have no durable proof that their parent
                # and owned source were settled. Reconcile every exact row only
                # after the provider migration has terminalized ambiguous rows.
                conn.execute(
                    """
                        UPDATE jobs
                        SET terminal_projection_pending = 1
                        WHERE status IN (?, ?, ?)
                        """,
                    (
                        JobStatus.COMPLETED.value,
                        JobStatus.FAILED.value,
                        JobStatus.CANCELED.value,
                    ),
                )
            conn.execute(
                """
                    CREATE INDEX IF NOT EXISTS idx_jobs_status_next_retry_at
                    ON jobs(status, next_retry_at)
                    """
            )
            conn.execute(
                """
                    CREATE INDEX IF NOT EXISTS idx_jobs_terminal_projection_pending
                    ON jobs(terminal_projection_pending, created_at, id)
                    """
            )
            # Older builds could persist offset-aware retry timestamps. Normalize
            # them once at startup so due-job queries stay indexable in SQLite.
            # Find them in the index; a table scan would read every stored payload.
            retry_rows = conn.execute(
                """
                    SELECT id, next_retry_at FROM jobs WHERE rowid IN (
                        SELECT rowid FROM jobs INDEXED BY idx_jobs_status_next_retry_at
                        WHERE next_retry_at != ''
                    )
                    """
            ).fetchall()
            retry_updates = []
            for row in retry_rows:
                raw_retry_at = str(row["next_retry_at"] or "")
                normalized_retry_at = _normalize_retry_iso(raw_retry_at)
                if normalized_retry_at != raw_retry_at:
                    retry_updates.append((normalized_retry_at, row["id"]))
            if retry_updates:
                conn.executemany(
                    "UPDATE jobs SET next_retry_at = ? WHERE id = ?",
                    retry_updates,
                )
            init_checkpoint_schema(conn)
            conn.commit()

    def transcription_checkpoint(
        self, job_id: str, *, source_digest: str, source_path: Path, execution_route: dict[str, Any]
    ) -> DurableTranscriptionCheckpoint:
        job = self.get(job_id)
        if job is None or job.status != JobStatus.RUNNING:
            raise RuntimeError("Transcription checkpoint requires a running job")
        return DurableTranscriptionCheckpoint(
            self._db_path,
            job_id=job_id,
            attempt=job.attempts,
            source_digest=source_digest,
            source_path=source_path,
            execution_route=execution_route,
        )

    def has_transcription_checkpoint(self, job_id: str) -> bool:
        with self._connect() as conn:
            return (
                conn.execute("SELECT 1 FROM transcription_checkpoints WHERE job_id = ?", (job_id,)).fetchone()
                is not None
            )

    def checkpoint_source_path(self, job_id: str) -> Path | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT source_path FROM transcription_checkpoints WHERE job_id = ?", (job_id,)
            ).fetchone()
            return Path(row["source_path"]) if row is not None else None

    _RESUMABLE_CHECKPOINT = """
        SELECT c.source_path FROM jobs j JOIN transcription_checkpoints c ON c.job_id = j.id
        WHERE j.status IN ('failed', 'canceled')
          AND NOT EXISTS (
              SELECT 1 FROM transcription_parts p WHERE p.job_id = j.id
              AND p.state NOT IN ('unsent', 'rejected', 'succeeded', 'remote')
          )
    """

    def checkpoint_resume_available(self, job_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute(self._RESUMABLE_CHECKPOINT + " AND j.id = ?", (job_id,)).fetchone() is not None

    def transcript_resume_available(self, transcript_id: str) -> bool:
        """Only the newest job may resume, even if an older job has a usable checkpoint."""
        with self._connect() as conn:
            row = conn.execute(
                self._RESUMABLE_CHECKPOINT
                + " AND j.id = (SELECT id FROM jobs WHERE transcript_id = ? ORDER BY created_at DESC, id DESC LIMIT 1)",
                (transcript_id,),
            ).fetchone()
        return row is not None and Path(row["source_path"]).is_file()

    def list_soniox_cleanup(self, *, limit: int = 20) -> list[dict[str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT c.job_id, c.region, c.resource_kind, c.resource_id FROM soniox_resource_cleanup c "
                "ORDER BY (SELECT MAX(p.last_attempt_at) FROM soniox_resource_cleanup p WHERE p.job_id = c.job_id), "
                "c.job_id, CASE c.resource_kind WHEN 'transcription' THEN 0 ELSE 1 END "
                "LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
            return [dict(row) for row in rows]

    def note_soniox_cleanup_attempt(self, *, job_id: str) -> None:
        """Rotate failed jobs behind untouched cleanup while preserving their dependencies."""
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE soniox_resource_cleanup SET last_attempt_at = strftime('%s', 'now') WHERE job_id = ?",
                (job_id,),
            )
            conn.commit()

    def complete_soniox_cleanup(self, *, job_id: str, resource_kind: str, resource_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM soniox_resource_cleanup WHERE job_id = ? AND resource_kind = ? AND resource_id = ?",
                (job_id, resource_kind, resource_id),
            )
            conn.commit()
            return int(cursor.rowcount or 0) == 1

    def queue_checkpoint_resume(
        self,
        job_id: str,
        *,
        source_digest: str,
        expected_attempt: int,
        expected_parent: tuple[str, str] | None = None,
        duplicate_guard: Callable[[Path, sqlite3.Connection, str, str], AbstractContextManager[None]] | None = None,
    ) -> bool:
        """Explicitly queue only missing/definitely rejected parts or known remote IDs."""
        with self._lock, self._connect() as conn, ExitStack() as reservation:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT j.payload, j.transcript_id, j.type FROM jobs j JOIN transcription_checkpoints c ON c.job_id = j.id "
                "WHERE j.id = ? AND j.attempts = ? AND j.status IN ('failed', 'canceled') "
                "AND j.id = (SELECT id FROM jobs WHERE transcript_id = j.transcript_id "
                "ORDER BY created_at DESC, id DESC LIMIT 1) "
                "AND c.source_sha256 = ? "
                "AND NOT EXISTS (SELECT 1 FROM transcription_parts p WHERE p.job_id = j.id "
                "AND p.state NOT IN ('unsent', 'rejected', 'succeeded', 'remote'))",
                (job_id, expected_attempt, source_digest),
            ).fetchone()
            if row is None:
                conn.rollback()
                return False
            if duplicate_guard is not None:
                # Check the verified checkpoint's parent, then keep the
                # history reservation through the durable queue commit.
                reservation.enter_context(duplicate_guard(self._db_path, conn, row["transcript_id"], row["type"]))
            payload = json.loads(row["payload"])
            payload["checkpointResumeRequested"] = True
            # The flag also records past resumes. Never let it alone overrule
            # a later stop if the job's terminal write was interrupted.
            payload.pop("checkpointResumeFrom", None)
            if conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'transcripts' AND type = 'table'").fetchone():
                parent = conn.execute(
                    "SELECT status, updated_at FROM transcripts WHERE id = ? AND type = ? "
                    "AND status IN ('failed', 'stopped') AND COALESCE(step, '') <> 'Deleting'",
                    (row["transcript_id"], row["type"]),
                ).fetchone()
                if expected_parent is not None and (parent is None or tuple(parent) != expected_parent):
                    conn.rollback()
                    return False
                if parent is not None:
                    expected_parent = (parent["status"], parent["updated_at"])
            if expected_parent is not None:
                status, updated_at = expected_parent
                payload["checkpointResumeFrom"] = {
                    "status": status,
                    "updatedAt": updated_at,
                    "attempt": expected_attempt,
                }
            conn.execute(
                "UPDATE transcription_parts SET state = 'unsent', status = NULL "
                "WHERE job_id = ? AND state = 'rejected'",
                (job_id,),
            )
            conn.execute(
                "UPDATE jobs SET status = 'queued', payload = ?, terminal_projection_pending = 0, "
                "next_retry_at = '', last_error = '', updated_at = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), _now_iso(), job_id),
            )
            conn.commit()
            return True

    def project_checkpoint_resume(
        self,
        job_id: str,
        *,
        transcript_id: str,
        kind: str,
        previous_status: str,
        previous_updated_at: str,
        save_parent: Callable[[Path, sqlite3.Connection], bool],
    ) -> bool:
        """Consume the exact resume permission with the history transition."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM jobs WHERE transcript_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (transcript_id,),
            ).fetchone()
            if row is None or row["id"] != job_id or row["type"] != kind:
                return False
            job = JobRecord.from_row(row)
            if not job.resumes_parent(previous_status, previous_updated_at):
                return False
            if not save_parent(self._db_path, conn):
                return False
            conn.execute(
                "UPDATE jobs SET payload = json_remove(payload, '$.checkpointResumeFrom') WHERE id = ?",
                (job_id,),
            )
            return True

    def enqueue(
        self,
        *,
        transcript_id: str,
        job_type: JobType | str,
        payload: dict[str, Any] | None = None,
        job_id: str | None = None,
    ) -> JobRecord:
        now = _now_iso()
        resolved_job_type = job_type if isinstance(job_type, JobType) else JobType(str(job_type))
        record = JobRecord(
            id=job_id or uuid4().hex,
            transcript_id=transcript_id,
            job_type=resolved_job_type,
            status=JobStatus.QUEUED,
            payload=_safe_route_payload(payload),
            attempts=0,
            next_retry_at="",
            last_error="",
            created_at=now,
            updated_at=now,
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    INSERT INTO jobs
                    (id, transcript_id, type, status, payload, attempts,
                     provider_request_state, provider_request_attempt,
                     next_retry_at, last_error, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                (
                    record.id,
                    record.transcript_id,
                    record.job_type.value,
                    record.status.value,
                    json.dumps(record.payload, ensure_ascii=False),
                    record.attempts,
                    record.provider_request_state,
                    record.provider_request_attempt,
                    record.next_retry_at,
                    record.last_error,
                    record.created_at,
                    record.updated_at,
                ),
            )
            conn.commit()
        return record

    def get(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return None
        return JobRecord.from_row(row)

    def get_by_transcript_id(self, transcript_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE transcript_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (transcript_id,),
            ).fetchone()
        if not row:
            return None
        return JobRecord.from_row(row)

    @contextmanager
    def guard_orphan_upload(
        self,
        transcript_id: str,
        *,
        history_path: Path,
        history: sqlite3.Connection,
        created_at: str,
        updated_at: str,
        title: str,
        source_url: str,
        workspace_exists: bool,
        job_type: JobType = JobType.FILE,
    ) -> Iterator[bool]:
        """Reserve both writers through optional source removal and the final history delete.

        A startup metadata snapshot and a missing job are only hints. Recheck
        that exact provisional parent after taking the same writer reservations
        as checkpoint resume, including when history and jobs share a database.
        """
        with self._lock, ExitStack() as reservations:
            jobs = history if self._db_path == history_path else reservations.enter_context(self._connect())
            reservations.enter_context(history)
            jobs.execute("BEGIN IMMEDIATE")
            if jobs is not history:
                history.execute("BEGIN IMMEDIATE")
            parent = history.execute(
                """
                SELECT 1 FROM transcripts WHERE id = ? AND type = ?
                  AND status = 'processing' AND step = 'Queued'
                  AND created_at = ? AND updated_at = ? AND title = ?
                  AND (COALESCE(source_url, '') = ? OR (type = 'file' AND COALESCE(source_url, '') = ''))
                  AND COALESCE(content, '') = ''
                  AND COALESCE(summary, '') = ''
                  AND NOT EXISTS (SELECT 1 FROM transcription_attempts WHERE transcript_id = ?)
                  AND NOT EXISTS (SELECT 1 FROM transcript_source_assets WHERE transcript_id = ?)
                """,
                (
                    transcript_id,
                    job_type.value,
                    created_at,
                    updated_at,
                    title,
                    source_url,
                    transcript_id,
                    transcript_id,
                ),
            ).fetchone()
            if (
                parent is None
                or jobs.execute(
                    "SELECT 1 FROM jobs WHERE transcript_id = ? OR id = ? LIMIT 1", (transcript_id, transcript_id)
                ).fetchone()
            ):
                yield False
                return

            # Only inspect paths for an actual orphan workspace. Matching the
            # complete upload token conservatively covers either slash style
            # and Windows case aliases without opening any other job's file.
            if workspace_exists:
                referenced = jobs.execute(
                    """
                    SELECT 1 FROM jobs WHERE type = 'file' AND (
                        transcript_id = ? COLLATE NOCASE OR instr(lower(json_extract(payload, '$.path')), ?)
                    )
                    UNION ALL SELECT 1 FROM transcription_checkpoints WHERE instr(lower(source_path), ?)
                    LIMIT 1
                    """,
                    (transcript_id, transcript_id, transcript_id),
                ).fetchone()
                if (
                    referenced
                    or history.execute(
                        """
                        SELECT 1 FROM transcript_source_assets WHERE instr(lower(relative_path), ?)
                        UNION ALL SELECT 1 FROM transcripts WHERE type = 'file' AND id != ?
                          AND (id = ? COLLATE NOCASE OR instr(lower(source_url), ?))
                        LIMIT 1
                        """,
                        (transcript_id, transcript_id, transcript_id, transcript_id),
                    ).fetchone()
                ):
                    yield False
                    return
            yield True

    def freeze_execution_route(
        self,
        job_id: str,
        route: dict[str, Any],
    ) -> bool:
        """Persist an immutable provider/model/format decision for a job.

        A queued route may initially omit the exact source format.  After a
        local container+codec probe, the same provider/model/capability entry
        may be refined exactly once with a verified format.  Any later attempt
        to switch provider, model, route, capability revision, or selected
        format fails closed.
        """

        candidate = _safe_execution_route(route)
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, payload FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None or str(row["status"]) not in {
                JobStatus.QUEUED.value,
                JobStatus.RUNNING.value,
            }:
                conn.rollback()
                return False
            try:
                payload = json.loads(row["payload"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            existing_raw = payload.get("executionRoute")
            executed_raw = payload.get("executedRoute")
            if isinstance(executed_raw, dict):
                try:
                    executed = _safe_execution_route(executed_raw)
                except ValueError:
                    conn.rollback()
                    return False
                if executed != candidate:
                    conn.rollback()
                    return False
            if isinstance(existing_raw, dict):
                try:
                    existing = _safe_execution_route(existing_raw)
                except ValueError:
                    conn.rollback()
                    return False
                if existing == candidate:
                    conn.rollback()
                    return True
                if not _execution_route_can_finalize(existing, candidate):
                    conn.rollback()
                    return False
            payload["executionRoute"] = candidate
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET payload = ?, updated_at = ?
                    WHERE id = ? AND status IN (?, ?)
                    """,
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                    job_id,
                    JobStatus.QUEUED.value,
                    JobStatus.RUNNING.value,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                return False
            conn.commit()
            return True

    def record_executed_route(
        self,
        job_id: str,
        route: dict[str, Any],
    ) -> bool:
        """Record a completed route only when it matches the frozen selection.

        The transaction is idempotent.  It cannot replace a provider route with
        captions (or vice versa), including after a remote upload has started.
        """

        candidate = _safe_execution_route(route)
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, payload FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if row is None or str(row["status"]) not in {
                JobStatus.QUEUED.value,
                JobStatus.RUNNING.value,
                JobStatus.COMPLETED.value,
            }:
                conn.rollback()
                return False
            try:
                payload = json.loads(row["payload"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            selected_raw = payload.get("executionRoute")
            if not isinstance(selected_raw, dict):
                conn.rollback()
                return False
            try:
                selected = _safe_execution_route(selected_raw)
            except ValueError:
                conn.rollback()
                return False
            if selected != candidate:
                conn.rollback()
                return False
            executed_raw = payload.get("executedRoute")
            if isinstance(executed_raw, dict):
                try:
                    executed = _safe_execution_route(executed_raw)
                except ValueError:
                    conn.rollback()
                    return False
                conn.rollback()
                return executed == candidate
            payload["executedRoute"] = candidate
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET payload = ?, updated_at = ?
                    WHERE id = ? AND status IN (?, ?, ?)
                    """,
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                    job_id,
                    JobStatus.QUEUED.value,
                    JobStatus.RUNNING.value,
                    JobStatus.COMPLETED.value,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                return False
            conn.commit()
            return True

    def delete_by_transcript_id(self, transcript_id: str) -> int:
        """Remove all lifecycle rows owned by a deleted transcript."""
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM jobs WHERE transcript_id = ?",
                (transcript_id,),
            )
            conn.commit()
            return max(0, int(cursor.rowcount or 0))

    def delete_exact(self, job_id: str, *, expected_transcript_id: str) -> bool:
        """Delete one exact lifecycle row without widening ownership."""

        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM jobs WHERE id = ? AND transcript_id = ?",
                (job_id, expected_transcript_id),
            )
            conn.commit()
            return int(cursor.rowcount or 0) == 1

    @contextmanager
    def guard_running_write(
        self,
        transcript_id: str,
        claim: tuple[str, int],
        target_path: Path,
        target: sqlite3.Connection,
    ) -> Iterator[None]:
        """Check the dispatch attempt inside the writer that publishes its result.

        For split databases reserve jobs before history, matching dispatch.
        For shared databases check on the target connection to avoid taking
        a second writer on the same SQLite file.
        """
        with ExitStack() as locks:
            if target_path.resolve() == self._db_path.resolve():
                jobs = target
            else:
                locks.enter_context(self._lock)
                jobs = locks.enter_context(self._connect())
                jobs.execute("BEGIN IMMEDIATE")
            target.execute("BEGIN IMMEDIATE")
            row = jobs.execute(
                "SELECT id, attempts, status FROM jobs WHERE transcript_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (transcript_id,),
            ).fetchone()
            if row is None or row["status"] != JobStatus.RUNNING.value or (row["id"], row["attempts"]) != claim:
                raise JobClaimLost("The transcription attempt is no longer current")
            yield

    def project_inactive_parent(
        self,
        transcript_id: str,
        *,
        queued: tuple[str, int] | None,
        queued_revision: str | None = None,
        save_parent: Callable[[Path, sqlite3.Connection], bool],
    ) -> bool:
        """Publish deletion (no active work) or a change to an exact queued attempt.

        Hold the same writer used by claim and resume until the conditional
        history write commits, including when history has its own database.
        """
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if queued is None:
                active = conn.execute(
                    "SELECT 1 FROM jobs WHERE transcript_id = ? AND status IN ('queued', 'running') LIMIT 1",
                    (transcript_id,),
                ).fetchone()
                if active is not None:
                    return False
            else:
                row = conn.execute(
                    "SELECT id, attempts, status, updated_at FROM jobs WHERE transcript_id = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    (transcript_id,),
                ).fetchone()
                if (
                    row is None
                    or row["status"] != JobStatus.QUEUED.value
                    or (row["id"], row["attempts"]) != queued
                    or (queued_revision is not None and row["updated_at"] != queued_revision)
                ):
                    return False
            return save_parent(self._db_path, conn)

    @staticmethod
    def _pending_exclusion(transcript_ids: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
        # Skip the subquery entirely on ordinary scans. Bind a single array so
        # even a large set of uncertain commits cannot exhaust SQLite variables.
        if not transcript_ids:
            return "", ()
        return "AND transcript_id NOT IN (SELECT value FROM json_each(?))", (json.dumps(transcript_ids),)

    def list_pending(self, *, limit: int = 100, excluded_transcript_ids: tuple[str, ...] = ()) -> list[JobRecord]:
        now = _now_iso()
        query_limit = max(1, int(limit))
        exclusion, params = self._pending_exclusion(excluded_transcript_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM jobs
                WHERE status = ?
                  AND (next_retry_at = '' OR next_retry_at IS NULL OR next_retry_at <= ?)
                  AND id = (SELECT newer.id FROM jobs newer WHERE newer.transcript_id = jobs.transcript_id
                            ORDER BY newer.created_at DESC, newer.id DESC LIMIT 1)
                  {exclusion}
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (JobStatus.QUEUED.value, now, *params, query_limit),
            ).fetchall()
        return [JobRecord.from_row(row) for row in rows]

    def list_terminal_projection_pending(
        self,
        *,
        limit: int = 100,
        after_created_at: str = "",
        after_id: str = "",
    ) -> list[JobRecord]:
        """List terminal rows whose parent/source settlement is not durable."""

        query_limit = max(1, int(limit))
        terminal_statuses = (
            JobStatus.COMPLETED.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELED.value,
        )
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE terminal_projection_pending = 1
                  AND status IN (?, ?, ?)
                  AND (
                    ? = '' OR created_at > ?
                    OR (created_at = ? AND id > ?)
                  )
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (
                    *terminal_statuses,
                    after_created_at,
                    after_created_at,
                    after_created_at,
                    after_id,
                    query_limit,
                ),
            ).fetchall()
        return [JobRecord.from_row(row) for row in rows]

    def list_running_job_ids(self) -> tuple[str, ...]:
        """Snapshot exact jobs that were already running at process start."""
        return tuple(self.snapshot_running_jobs())

    def snapshot_running_jobs(self) -> RunningJobSnapshot:
        """Read all claim revisions in one query, without loading job payloads."""

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, attempts, updated_at, provider_request_state FROM jobs
                WHERE status = ?
                ORDER BY created_at ASC, id ASC
                """,
                (JobStatus.RUNNING.value,),
            ).fetchall()
        return RunningJobSnapshot(
            {row["id"]: (row["attempts"], row["updated_at"], row["provider_request_state"]) for row in rows}
        )

    def seconds_until_next_retry(self, *, excluded_transcript_ids: tuple[str, ...] = ()) -> float | None:
        now = datetime.now()
        exclusion, params = self._pending_exclusion(excluded_transcript_ids)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT next_retry_at
                FROM jobs
                WHERE status = ?
                  AND next_retry_at != ''
                  AND id = (SELECT newer.id FROM jobs newer WHERE newer.transcript_id = jobs.transcript_id
                            ORDER BY newer.created_at DESC, newer.id DESC LIMIT 1)
                  {exclusion}
                ORDER BY next_retry_at ASC
                LIMIT 1
                """,
                (JobStatus.QUEUED.value, *params),
            ).fetchone()
        if not row:
            return None
        retry_at = _parse_iso(row["next_retry_at"] or "")
        if retry_at is None:
            return None
        return max(0.0, (retry_at - now).total_seconds())

    def list_running_provider_outcomes(
        self,
        *,
        limit: int = 100,
        eligible_job_ids: Iterable[str] | None = None,
    ) -> list[JobRecord]:
        """Return running jobs whose remote outcome cannot be replayed blindly."""

        query_limit = max(1, min(1000, int(limit)))
        eligible = (
            tuple(dict.fromkeys(str(item) for item in eligible_job_ids if str(item)))
            if eligible_job_ids is not None
            else None
        )
        if eligible is not None and not eligible:
            return []
        with self._connect() as conn:
            if eligible is None:
                rows = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = ?
                      AND provider_request_attempt = attempts
                      AND provider_request_state IN (?, ?)
                    ORDER BY created_at ASC, id ASC
                    LIMIT ?
                    """,
                    (
                        JobStatus.RUNNING.value,
                        PROVIDER_REQUEST_MAY_BE_COMMITTED,
                        PROVIDER_REQUEST_RESULT_DURABLE,
                        query_limit,
                    ),
                ).fetchall()
            else:
                # SQLite commonly limits a statement to 999 bound values.
                # Query the immutable startup allowlist in bounded chunks, then
                # apply the global deterministic ordering and page limit.
                collected: list[sqlite3.Row] = []
                for offset in range(0, len(eligible), 400):
                    chunk = eligible[offset : offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    collected.extend(
                        conn.execute(
                            f"""
                            SELECT * FROM jobs
                            WHERE id IN ({placeholders})
                              AND status = ?
                              AND provider_request_attempt = attempts
                              AND provider_request_state IN (?, ?)
                            """,
                            (
                                *chunk,
                                JobStatus.RUNNING.value,
                                PROVIDER_REQUEST_MAY_BE_COMMITTED,
                                PROVIDER_REQUEST_RESULT_DURABLE,
                            ),
                        ).fetchall()
                    )
                rows = sorted(
                    collected,
                    key=lambda row: (str(row["created_at"]), str(row["id"])),
                )[:query_limit]
        return [JobRecord.from_row(row) for row in rows]

    def _transition_provider_request_state(
        self,
        job_id: str,
        *,
        expected_states: tuple[str, ...],
        target_state: str,
    ) -> bool:
        if target_state not in _PROVIDER_REQUEST_STATES or any(
            state not in _PROVIDER_REQUEST_STATES for state in expected_states
        ):
            raise ValueError("Provider request state is invalid")
        now = _now_iso()
        placeholders = ",".join("?" for _ in expected_states)
        sql = f"""
            UPDATE jobs
            SET provider_request_state = ?, updated_at = ?
            WHERE id = ? AND status = ?
              AND provider_request_attempt = attempts
              AND provider_request_state IN ({placeholders})
        """
        params: list[Any] = [
            target_state,
            now,
            job_id,
            JobStatus.RUNNING.value,
            *expected_states,
        ]
        with self._lock, self._connect() as conn:
            cursor = conn.execute(sql, params)
            conn.commit()
            return int(cursor.rowcount or 0) == 1

    def mark_provider_request_may_be_committed(self, job_id: str) -> bool:
        return self._transition_provider_request_state(
            job_id,
            expected_states=(
                PROVIDER_REQUEST_NOT_STARTED,
                PROVIDER_REQUEST_MAY_BE_COMMITTED,
            ),
            target_state=PROVIDER_REQUEST_MAY_BE_COMMITTED,
        )

    def mark_provider_request_safe_to_retry(self, job_id: str) -> bool:
        return self._transition_provider_request_state(
            job_id,
            expected_states=(
                PROVIDER_REQUEST_NOT_STARTED,
                PROVIDER_REQUEST_MAY_BE_COMMITTED,
            ),
            target_state=PROVIDER_REQUEST_NOT_STARTED,
        )

    def mark_provider_result_durable(
        self,
        job_id: str,
        *,
        attempt_id: str,
    ) -> bool:
        """Bind one paid provider result to its exact durable artifact attempt."""

        normalized_attempt_id = str(attempt_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", normalized_attempt_id):
            raise ValueError("Provider result attempt id is invalid")
        now = _now_iso()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, attempts, provider_request_attempt, "
                "provider_request_state, payload FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != JobStatus.RUNNING.value
                or int(row["provider_request_attempt"] or 0) != int(row["attempts"] or 0)
                or str(row["provider_request_state"])
                not in {
                    PROVIDER_REQUEST_MAY_BE_COMMITTED,
                    PROVIDER_REQUEST_RESULT_DURABLE,
                }
            ):
                conn.rollback()
                return False
            try:
                payload = json.loads(row["payload"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            existing = str(payload.get("providerResultAttemptId") or "").strip()
            if existing and existing != normalized_attempt_id:
                conn.rollback()
                return False
            payload["providerResultAttemptId"] = normalized_attempt_id
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET provider_request_state = ?, payload = ?, updated_at = ?
                    WHERE id = ? AND status = ?
                      AND provider_request_attempt = attempts
                      AND provider_request_state IN (?, ?)
                    """,
                (
                    PROVIDER_REQUEST_RESULT_DURABLE,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                    job_id,
                    JobStatus.RUNNING.value,
                    PROVIDER_REQUEST_MAY_BE_COMMITTED,
                    PROVIDER_REQUEST_RESULT_DURABLE,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                return False
            conn.commit()
            return True

    @staticmethod
    def _running_provider_outcome(conn: sqlite3.Connection, job_id: str, *, require_latest: bool) -> sqlite3.Row | None:
        """Read a fenced attempt while the caller owns the job writer."""
        return conn.execute(
            """
            SELECT * FROM jobs WHERE id = ? AND status = ?
              AND provider_request_attempt = attempts AND provider_request_state IN (?, ?)
              AND (? = 0 OR id = (
                  SELECT newer.id FROM jobs AS newer WHERE newer.transcript_id = jobs.transcript_id
                  ORDER BY newer.created_at DESC, newer.id DESC LIMIT 1
              ))
            """,
            (
                job_id,
                JobStatus.RUNNING.value,
                PROVIDER_REQUEST_MAY_BE_COMMITTED,
                PROVIDER_REQUEST_RESULT_DURABLE,
                require_latest,
            ),
        ).fetchone()

    def fail_unknown_provider_outcome(self, expected: JobRecord, *, last_error: str) -> JobRecord | None:
        """Reserve a failed projection only while the inspected outcome is still current."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._running_provider_outcome(conn, expected.id, require_latest=True)
            if row is None or JobRecord.from_row(row) != expected:
                conn.rollback()
                return None
            failed = conn.execute(
                """
                UPDATE jobs SET status = ?, updated_at = ?, next_retry_at = '',
                    last_error = ?, terminal_projection_pending = 1
                WHERE id = ? RETURNING *
                """,
                (JobStatus.FAILED.value, _now_iso(), last_error, expected.id),
            ).fetchone()
            if failed is None:
                # The writer still owns the verified row. A rejected write
                # leaves the same intent outstanding for the next scan.
                raise sqlite3.OperationalError("Provider outcome failure was not stored")
            conn.commit()
            return JobRecord.from_row(failed)

    def queue_provider_result_recovery(
        self,
        job_id: str,
        *,
        retry_at: str = "",
        expected_job: JobRecord | None = None,
        bind_attempt_id: str | None = None,
    ) -> bool:
        """Queue a verified result without taking back a peer's newer claim."""

        if bind_attempt_id is not None and (
            expected_job is None or not re.fullmatch(r"[A-Za-z0-9._-]{1,160}", bind_attempt_id)
        ):
            raise ValueError("A recovered binding requires an exact job and valid attempt id")
        now = _now_iso()
        normalized_retry_at = _normalize_retry_iso(retry_at)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._running_provider_outcome(conn, job_id, require_latest=expected_job is not None)
            if row is None:
                conn.rollback()
                return False
            # BEGIN IMMEDIATE keeps this revision stable through the UPDATE.
            # A peer can have queued and reclaimed the very same paid result
            # while the scanner was validating its route and local artifact.
            current = JobRecord.from_row(row)
            if expected_job is not None and current != expected_job:
                conn.rollback()
                return False
            payload = row["payload"]
            if bind_attempt_id is not None:
                # The stage may have committed just before the original
                # process exited. Bind its unique match and queue it together.
                if current.payload.get("providerResultAttemptId"):
                    conn.rollback()
                    return False
                payload = json.dumps(
                    {**current.payload, "providerResultAttemptId": bind_attempt_id}, ensure_ascii=False, sort_keys=True
                )
            elif not current.provider_result_attempt_id:
                conn.rollback()
                return False
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET status = ?, provider_request_state = ?, payload = ?,
                        next_retry_at = ?, last_error = '', updated_at = ?
                    WHERE id = ? AND status = ?
                      AND provider_request_attempt = attempts
                      AND provider_request_state IN (?, ?)
                    """,
                (
                    JobStatus.QUEUED.value,
                    PROVIDER_REQUEST_RESULT_DURABLE,
                    payload,
                    normalized_retry_at,
                    now,
                    job_id,
                    JobStatus.RUNNING.value,
                    PROVIDER_REQUEST_MAY_BE_COMMITTED,
                    PROVIDER_REQUEST_RESULT_DURABLE,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                if expected_job is not None:
                    raise sqlite3.OperationalError("Provider result recovery was not queued")
                return False
            conn.commit()
            return True

    def reset_running_to_queued(
        self,
        *,
        eligible_job_ids: Iterable[str] | None = None,
    ) -> int:
        """Reset interrupted requests, preserving peer claims newer than a startup snapshot."""
        now = _now_iso()
        eligible = (
            tuple(dict.fromkeys(str(item) for item in eligible_job_ids if str(item)))
            if eligible_job_ids is not None
            else None
        )
        if eligible is not None and not eligible:
            return 0
        with self._lock, self._connect() as conn:
            if isinstance(eligible_job_ids, RunningJobSnapshot):
                # The worker may have been reclaimed between the provider scan
                # and this write. Check every original claim inside its UPDATE.
                cursor = conn.executemany(
                    """
                    UPDATE jobs SET status = ?, updated_at = ?
                    WHERE id = ? AND attempts = ? AND updated_at = ? AND status = ?
                      AND provider_request_attempt = attempts AND provider_request_state = ?
                      AND id = (
                          SELECT newer.id FROM jobs AS newer WHERE newer.transcript_id = jobs.transcript_id
                          ORDER BY newer.created_at DESC, newer.id DESC LIMIT 1
                      )
                    """,
                    (
                        (JobStatus.QUEUED.value, now, job_id, attempts, updated_at, JobStatus.RUNNING.value, state)
                        for job_id, (attempts, updated_at, state) in eligible_job_ids.revisions.items()
                        if state == PROVIDER_REQUEST_NOT_STARTED
                    ),
                )
                changed = max(0, cursor.rowcount)
            elif eligible is None:
                cursor = conn.execute(
                    """
                        UPDATE jobs
                        SET status = ?, updated_at = ?
                        WHERE status = ?
                          AND provider_request_state = ?
                          AND provider_request_attempt = attempts
                        """,
                    (
                        JobStatus.QUEUED.value,
                        now,
                        JobStatus.RUNNING.value,
                        PROVIDER_REQUEST_NOT_STARTED,
                    ),
                )
                changed = int(cursor.rowcount or 0)
            else:
                changed = 0
                for offset in range(0, len(eligible), 400):
                    chunk = eligible[offset : offset + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    cursor = conn.execute(
                        f"""
                            UPDATE jobs
                            SET status = ?, updated_at = ?
                            WHERE id IN ({placeholders})
                              AND status = ?
                              AND provider_request_state = ?
                              AND provider_request_attempt = attempts
                            """,
                        (
                            JobStatus.QUEUED.value,
                            now,
                            *chunk,
                            JobStatus.RUNNING.value,
                            PROVIDER_REQUEST_NOT_STARTED,
                        ),
                    )
                    changed += int(cursor.rowcount or 0)
            conn.commit()
            return changed

    def mark_running(
        self,
        job_id: str,
        *,
        dispatch_guard: Callable[[Path, sqlite3.Connection, JobRecord], AbstractContextManager[bool]] | None = None,
    ) -> bool:
        with self._lock, self._connect() as conn, ExitStack() as reservation:
            if dispatch_guard is not None:
                # The earlier SELECT is only a scheduling hint. A stop, a
                # new attempt or a rescheduled retry can win before this lock.
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM jobs WHERE transcript_id = (SELECT transcript_id FROM jobs WHERE id = ?) "
                    "ORDER BY created_at DESC, id DESC LIMIT 1",
                    (job_id,),
                ).fetchone()
                if row is None or row["id"] != job_id:
                    return False
                job = JobRecord.from_row(row)
                if not job.is_due() or not reservation.enter_context(dispatch_guard(self._db_path, conn, job)):
                    return False
            now = _now_iso()
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET status = ?, updated_at = ?, attempts = attempts + 1,
                        provider_request_attempt = attempts + 1,
                        provider_request_state = CASE
                            WHEN provider_request_state = ? THEN ?
                            ELSE ?
                        END,
                        next_retry_at = '', last_error = ''
                    WHERE id = ? AND status = ?
                    """,
                (
                    JobStatus.RUNNING.value,
                    now,
                    PROVIDER_REQUEST_RESULT_DURABLE,
                    PROVIDER_REQUEST_RESULT_DURABLE,
                    PROVIDER_REQUEST_NOT_STARTED,
                    job_id,
                    JobStatus.QUEUED.value,
                ),
            )
            conn.commit()
            return int(cursor.rowcount or 0) == 1

    def mark_completed(self, job_id: str) -> bool:
        return self._update_status(
            job_id,
            JobStatus.COMPLETED,
            updated_at=_now_iso(),
            next_retry_at="",
            last_error="",
            # Some direct/import-style jobs complete without a separately
            # persisted running phase.  Preserve that contract while still
            # preventing a late worker callback from overwriting a terminal
            # cancellation or failure.
            expected_statuses=(JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.COMPLETED),
            arm_terminal_projection=True,
        )

    def mark_canceled(self, job_id: str, *, last_error: str = "") -> bool:
        return self._update_status(
            job_id,
            JobStatus.CANCELED,
            updated_at=_now_iso(),
            next_retry_at="",
            last_error=last_error,
            expected_statuses=(JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.CANCELED),
            arm_terminal_projection=True,
        )

    def mark_failed(self, job_id: str, *, last_error: str) -> bool:
        return self._update_status(
            job_id,
            JobStatus.FAILED,
            updated_at=_now_iso(),
            next_retry_at="",
            last_error=last_error,
            expected_statuses=(JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.FAILED),
            arm_terminal_projection=True,
        )

    def clear_terminal_projection_pending(
        self,
        job_id: str,
        *,
        expected_status: JobStatus,
        expected_projection: JobRecord | None = None,
    ) -> bool:
        """Acknowledge complete parent/source settlement for one terminal row."""

        if expected_status not in {
            JobStatus.COMPLETED,
            JobStatus.FAILED,
            JobStatus.CANCELED,
        }:
            raise ValueError("terminal projection can only be cleared for a terminal job")
        now = _now_iso()
        with self._lock, self._connect() as conn:
            if expected_projection is not None:
                conn.execute("BEGIN IMMEDIATE")
                if expected_projection.id != job_id or not self._owns_projection(conn, expected_projection):
                    return False
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET terminal_projection_pending = 0, updated_at = ?
                    WHERE id = ? AND status = ? AND terminal_projection_pending = 1
                    """,
                (now, job_id, expected_status.value),
            )
            if int(cursor.rowcount or 0) == 1:
                conn.commit()
                return True
            row = conn.execute(
                "SELECT status, terminal_projection_pending FROM jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            conn.rollback()
        return bool(
            row is not None
            and str(row["status"]) == expected_status.value
            and not bool(row["terminal_projection_pending"])
        )

    def defer_pending_recovery(self, job: JobRecord, *, delay: float, missing_parent: bool = False) -> None:
        """Back off one unverified row without modifying a subsequent claim or any paid result."""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET status = ?, updated_at = ?, next_retry_at = ?, last_error = ?
                WHERE id = ? AND status = 'queued' AND updated_at = ? AND attempts = ?
                """,
                (
                    "failed" if missing_parent else "queued",
                    _now_iso(),
                    "" if missing_parent else (datetime.now() + timedelta(seconds=max(1.0, delay))).isoformat(),
                    "Checkpoint history is missing" if missing_parent else "Waiting for transcript history",
                    job.id,
                    job.updated_at,
                    job.attempts,
                ),
            )

    def revoke_unprojected_resume(self, job: JobRecord) -> JobRecord | None:
        """Invalidate a pending reopen even if terminal status writes are unavailable.

        The previous terminal transcript then wins normal reconciliation. A
        different request, a claimed job or an already consumed grant must
        never be modified by this fallback.
        """
        origin = job.payload.get("checkpointResumeFrom")
        if not isinstance(origin, dict):
            return None
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE jobs SET payload = json_remove(payload, '$.checkpointResumeFrom'),
                                updated_at = ?, next_retry_at = ''
                WHERE id = ? AND attempts = ? AND status = 'queued' AND updated_at = ?
                  AND id = (SELECT id FROM jobs WHERE transcript_id = ? ORDER BY created_at DESC, id DESC LIMIT 1)
                  AND json_extract(payload,'$.checkpointResumeFrom.attempt') = attempts
                  AND json_extract(payload,'$.checkpointResumeFrom.status') = ?
                  AND json_extract(payload,'$.checkpointResumeFrom.updatedAt') = ?
                RETURNING *
                """,
                (
                    _now_iso(),
                    job.id,
                    job.attempts,
                    job.updated_at,
                    job.transcript_id,
                    origin.get("status"),
                    origin.get("updatedAt"),
                ),
            )
            row = cursor.fetchone()
            return JobRecord.from_row(row) if row is not None else None

    def cancel_pending_transcript(self, job: JobRecord) -> str | None:
        """Acquire a stopped intent only if the latest job still awaits a runner."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                UPDATE jobs SET status = 'canceled', updated_at = ?, next_retry_at = '',
                    last_error = 'Stopped by user', terminal_projection_pending = 1
                WHERE id = (
                    SELECT id FROM jobs WHERE transcript_id = ?
                    ORDER BY created_at DESC, id DESC LIMIT 1
                ) AND id = ? AND type = ? AND attempts = ? AND updated_at = ? AND status = 'queued'
                RETURNING id
                """,
                (_now_iso(), job.transcript_id, job.id, job.job_type.value, job.attempts, job.updated_at),
            ).fetchone()
            return str(row["id"]) if row else None

    def pending_revision_from_history(
        self, history_path: Path, history: sqlite3.Connection, transcript_id: str
    ) -> tuple[str, int, str] | None:
        """Recover an exact cancellation key if only the queue connection failed."""
        if self._db_path != history_path:
            return None
        row = history.execute(
            "SELECT id, attempts, updated_at, status FROM jobs WHERE transcript_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (transcript_id,),
        ).fetchone()
        if not row or row["status"] != JobStatus.QUEUED.value:
            return None
        return row["id"], row["attempts"], row["updated_at"]

    @staticmethod
    def _owns_projection(conn: sqlite3.Connection, job: JobRecord) -> bool:
        """Check the latest revision inside the writer that will publish it."""
        row = conn.execute(
            "SELECT id, attempts, status, updated_at, created_at FROM jobs WHERE transcript_id = ? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (job.transcript_id,),
        ).fetchone()
        return row is not None and tuple(row) == (
            job.id,
            job.attempts,
            job.status.value,
            job.updated_at,
            job.created_at,
        )

    def project_canceled_parent(
        self, job: JobRecord, *, save_parent: Callable[[Path, sqlite3.Connection], bool]
    ) -> bool:
        """A stop cannot follow the job ID into another controller's checkpoint resume."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if job.status != JobStatus.CANCELED or not self._owns_projection(conn, job):
                return False
            return save_parent(self._db_path, conn)

    def mark_terminal_projection_pending(
        self,
        job_id: str,
        *,
        status: JobStatus,
        last_error: str = "",
        pending_only: JobRecord | None = None,
        expected_projection: JobRecord | None = None,
    ) -> bool:
        """Persist a reconstructable terminal intent or align a pending one."""

        if status not in {
            JobStatus.COMPLETED,
            JobStatus.FAILED,
            JobStatus.CANCELED,
        }:
            raise ValueError("terminal projection intent requires a terminal status")
        if pending_only is not None:
            if status != JobStatus.CANCELED or job_id != pending_only.id:
                raise ValueError("only a matching queued cancellation can be claimed before dispatch")
            return self.cancel_pending_transcript(pending_only) is not None
        now = _now_iso()
        with self._lock, self._connect() as conn:
            if expected_projection is not None:
                conn.execute("BEGIN IMMEDIATE")
                if expected_projection.id != job_id or not self._owns_projection(conn, expected_projection):
                    return False
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET status = ?, updated_at = ?, next_retry_at = '',
                        last_error = ?, terminal_projection_pending = 1
                    WHERE id = ? AND (
                        status IN (?, ?)
                        OR (
                            terminal_projection_pending = 1
                            AND status IN (?, ?, ?)
                        )
                    )
                    """,
                (
                    status.value,
                    now,
                    last_error,
                    job_id,
                    JobStatus.QUEUED.value,
                    JobStatus.RUNNING.value,
                    JobStatus.COMPLETED.value,
                    JobStatus.FAILED.value,
                    JobStatus.CANCELED.value,
                ),
            )
            conn.commit()
            return int(cursor.rowcount or 0) == 1

    def set_retry(self, job_id: str, *, retry_at: str, last_error: str = "") -> bool:
        normalized_retry_at = _normalize_retry_iso(retry_at)
        now = _now_iso()
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                    UPDATE jobs
                    SET status = ?, updated_at = ?, next_retry_at = ?, last_error = ?
                    WHERE id = ? AND status IN (?, ?)
                      AND (
                        status = ?
                        OR provider_request_attempt != attempts
                        OR provider_request_state = ?
                      )
                    """,
                (
                    JobStatus.QUEUED.value,
                    now,
                    normalized_retry_at,
                    last_error,
                    job_id,
                    JobStatus.QUEUED.value,
                    JobStatus.RUNNING.value,
                    JobStatus.QUEUED.value,
                    PROVIDER_REQUEST_NOT_STARTED,
                ),
            )
            conn.commit()
            return int(cursor.rowcount or 0) == 1

    def _update_status(
        self,
        job_id: str,
        status: JobStatus,
        *,
        updated_at: str,
        next_retry_at: str | None = None,
        last_error: str | None = None,
        expected_statuses: tuple[JobStatus, ...] = (),
        arm_terminal_projection: bool = False,
    ) -> bool:
        set_parts = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status.value, updated_at]
        if next_retry_at is not None:
            set_parts.append("next_retry_at = ?")
            params.append(next_retry_at)
        if last_error is not None:
            set_parts.append("last_error = ?")
            params.append(last_error)
        if arm_terminal_projection:
            # Evaluate against the old status. Repeating an idempotent terminal
            # write must never re-arm a projection that was already settled.
            set_parts.append(
                "terminal_projection_pending = CASE WHEN status IN (?, ?) THEN 1 ELSE terminal_projection_pending END"
            )
            params.extend((JobStatus.QUEUED.value, JobStatus.RUNNING.value))
        sql = f"UPDATE jobs SET {', '.join(set_parts)} WHERE id = ?"
        params.append(job_id)
        if expected_statuses:
            placeholders = ",".join("?" for _ in expected_statuses)
            sql += f" AND status IN ({placeholders})"
            params.extend(item.value for item in expected_statuses)

        with self._lock, self._connect() as conn:
            cursor = conn.execute(sql, params)
            conn.commit()
            changed = int(cursor.rowcount or 0)
        if changed == 0:
            logger.debug(f"JobStore: no rows updated for job_id={job_id}, status={status.value}")
            return False
        return True
