"""Durable canonical transcript artifact, attempt, and source-asset SQLite store."""

from __future__ import annotations

import sqlite3
import threading
import unicodedata
import weakref
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.data.transcript_artifact_attempts import _TranscriptArtifactAttemptsMixin
from src.data.transcript_artifact_models import (
    ALLOWED_ATTEMPT_TRANSITIONS as ALLOWED_ATTEMPT_TRANSITIONS,
)
from src.data.transcript_artifact_models import (
    CANONICAL_SEGMENTS_FTS_SCHEMA_KEY as CANONICAL_SEGMENTS_FTS_SCHEMA_KEY,
)
from src.data.transcript_artifact_models import (
    CANONICAL_SEGMENTS_FTS_SCHEMA_VERSION as CANONICAL_SEGMENTS_FTS_SCHEMA_VERSION,
)
from src.data.transcript_artifact_models import (
    TERMINAL_ATTEMPT_STATES as TERMINAL_ATTEMPT_STATES,
)
from src.data.transcript_artifact_models import (
    AlignmentQuality as AlignmentQuality,
)
from src.data.transcript_artifact_models import (
    ArtifactConflict as ArtifactConflict,
)
from src.data.transcript_artifact_models import (
    ArtifactInputDraft as ArtifactInputDraft,
)
from src.data.transcript_artifact_models import (
    ArtifactNotFound as ArtifactNotFound,
)
from src.data.transcript_artifact_models import (
    AttemptRecord as AttemptRecord,
)
from src.data.transcript_artifact_models import (
    AttemptState as AttemptState,
)
from src.data.transcript_artifact_models import (
    CanonicalArtifact as CanonicalArtifact,
)
from src.data.transcript_artifact_models import (
    CanonicalCommitResult as CanonicalCommitResult,
)
from src.data.transcript_artifact_models import (
    CanonicalHead as CanonicalHead,
)
from src.data.transcript_artifact_models import (
    CanonicalSegment as CanonicalSegment,
)
from src.data.transcript_artifact_models import (
    CanonicalSegmentDraft as CanonicalSegmentDraft,
)
from src.data.transcript_artifact_models import (
    InvalidAttemptTransition as InvalidAttemptTransition,
)
from src.data.transcript_artifact_models import (
    NormalizedStageResult as NormalizedStageResult,
)
from src.data.transcript_artifact_models import (
    RecoveryBundle as RecoveryBundle,
)
from src.data.transcript_artifact_models import (
    RouteSnapshot as RouteSnapshot,
)
from src.data.transcript_artifact_models import (
    RouteSnapshotDraft as RouteSnapshotDraft,
)
from src.data.transcript_artifact_models import (
    SourceAsset as SourceAsset,
)
from src.data.transcript_artifact_models import (
    SourceAssetState as SourceAssetState,
)
from src.data.transcript_artifact_models import (
    StageUnit as StageUnit,
)
from src.data.transcript_artifact_models import (
    TrackDerivationResult as TrackDerivationResult,
)
from src.data.transcript_artifact_models import (
    TrackRecoveryBundle as TrackRecoveryBundle,
)
from src.data.transcript_artifact_models import (
    TrackStageResult as TrackStageResult,
)
from src.data.transcript_artifact_models import (
    TranscriptArtifactStoreError as TranscriptArtifactStoreError,
)
from src.data.transcript_artifact_models import (
    UnsafeSnapshotValue as UnsafeSnapshotValue,
)
from src.data.transcript_artifact_models import (
    _alignment_quality as _alignment_quality,
)
from src.data.transcript_artifact_models import (
    _attempt_state as _attempt_state,
)
from src.data.transcript_artifact_models import (
    _canonical_json as _canonical_json,
)
from src.data.transcript_artifact_models import (
    _fts_query as _fts_query,
)
from src.data.transcript_artifact_models import (
    _json_array as _json_array,
)
from src.data.transcript_artifact_models import (
    _json_object as _json_object,
)
from src.data.transcript_artifact_models import (
    _key_is_sensitive as _key_is_sensitive,
)
from src.data.transcript_artifact_models import (
    _normalize_text as _normalize_text,
)
from src.data.transcript_artifact_models import (
    _now as _now,
)
from src.data.transcript_artifact_models import (
    _now_iso as _now_iso,
)
from src.data.transcript_artifact_models import (
    _parse_iso as _parse_iso,
)
from src.data.transcript_artifact_models import (
    _positive_duration_label as _positive_duration_label,
)
from src.data.transcript_artifact_models import (
    _preview as _preview,
)
from src.data.transcript_artifact_models import (
    _relative_runtime_path as _relative_runtime_path,
)
from src.data.transcript_artifact_models import (
    _require_sha256 as _require_sha256,
)
from src.data.transcript_artifact_models import (
    _safe_scalar as _safe_scalar,
)
from src.data.transcript_artifact_models import (
    _sha256_text as _sha256_text,
)
from src.data.transcript_artifact_models import (
    _snake_key as _snake_key,
)
from src.data.transcript_artifact_models import (
    _speaker_key as _speaker_key,
)
from src.data.transcript_artifact_models import (
    _validate_safe_persisted_json as _validate_safe_persisted_json,
)
from src.runtime.paths import database_path
from src.runtime.sqlite_guard import GuardedConnection


class TranscriptArtifactStore(_TranscriptArtifactAttemptsMixin):
    """SQLite boundary for frozen routes, attempts, and canonical artifacts."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        fault_injector: Callable[[str, sqlite3.Connection], None] | None = None,
    ) -> None:
        self._db_path = db_path or database_path()
        self._fault_injector = fault_injector
        self._thread_local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        self._connection_generation = 0
        self._schema_lock = threading.Lock()
        self._connection_finalizer = weakref.finalize(
            self,
            self._close_connection_list,
            self._connections,
            self._connections_lock,
        )
        self.init_schema()

    @staticmethod
    def _close_connection_list(
        connections: list[sqlite3.Connection],
        lock: threading.Lock | None = None,
    ) -> None:
        if lock is None:
            pending = list(connections)
            connections.clear()
        else:
            with lock:
                pending = list(connections)
                connections.clear()
        for conn in pending:
            with suppress(Exception):
                conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._thread_local, "conn", None)
        if conn is None or getattr(self._thread_local, "connection_generation", -1) != self._connection_generation:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path, timeout=30.0, check_same_thread=False, factory=GuardedConnection)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA cache_size=-512")
            self._thread_local.conn = conn
            with self._connections_lock:
                self._connections.append(conn)
                self._thread_local.connection_generation = self._connection_generation
        return conn

    def close(self) -> None:
        with self._connections_lock:
            pending = list(self._connections)
            self._connections.clear()
            self._connection_generation += 1
        self._close_connection_list(pending)
        self._thread_local.conn = None
        self._thread_local.connection_generation = self._connection_generation

    def _fault(self, name: str, conn: sqlite3.Connection) -> None:
        if self._fault_injector is not None:
            self._fault_injector(name, conn)

    def init_schema(self) -> None:
        """Create only additive tables/indexes; safe to run on every startup."""
        statements = (
            """
            CREATE TABLE IF NOT EXISTS transcription_attempts (
                id TEXT PRIMARY KEY,
                transcript_id TEXT NOT NULL,
                attempt_number INTEGER NOT NULL,
                workload TEXT NOT NULL,
                state TEXT NOT NULL,
                state_version INTEGER NOT NULL DEFAULT 0 CHECK(state_version >= 0),
                expected_head_generation INTEGER NOT NULL DEFAULT 0
                    CHECK(expected_head_generation >= 0),
                lease_owner TEXT NOT NULL DEFAULT '',
                lease_expires_at TEXT NOT NULL DEFAULT '',
                error_code TEXT NOT NULL DEFAULT '',
                error_message TEXT NOT NULL DEFAULT '',
                canonical_artifact_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT NOT NULL DEFAULT '',
                UNIQUE(transcript_id, attempt_number),
                FOREIGN KEY(transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS transcription_route_snapshots (
                id TEXT PRIMARY KEY,
                attempt_id TEXT NOT NULL UNIQUE,
                transcript_id TEXT NOT NULL,
                workload TEXT NOT NULL,
                source_track TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                transport TEXT NOT NULL,
                language TEXT NOT NULL,
                response_shape TEXT NOT NULL,
                timestamp_mode TEXT NOT NULL,
                diarization_mode TEXT NOT NULL,
                parser_id TEXT NOT NULL,
                parser_version TEXT NOT NULL,
                request_options_json TEXT NOT NULL DEFAULT '{}',
                local_worker_manifest_json TEXT NOT NULL DEFAULT '{}',
                snapshot_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(attempt_id) REFERENCES transcription_attempts(id) ON DELETE CASCADE,
                FOREIGN KEY(transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS transcription_stage_results (
                id TEXT PRIMARY KEY,
                attempt_id TEXT NOT NULL UNIQUE,
                route_snapshot_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                response_shape TEXT NOT NULL,
                parser_id TEXT NOT NULL,
                parser_version TEXT NOT NULL,
                transcript_text TEXT NOT NULL DEFAULT '',
                units_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '{}',
                result_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(attempt_id) REFERENCES transcription_attempts(id) ON DELETE CASCADE,
                FOREIGN KEY(route_snapshot_id) REFERENCES transcription_route_snapshots(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS transcription_track_stage_results (
                id TEXT PRIMARY KEY,
                attempt_id TEXT NOT NULL,
                route_snapshot_id TEXT NOT NULL,
                source_track TEXT NOT NULL,
                transcript_text TEXT NOT NULL DEFAULT '',
                units_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '{}',
                result_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(attempt_id, source_track),
                FOREIGN KEY(attempt_id) REFERENCES transcription_attempts(id) ON DELETE CASCADE,
                FOREIGN KEY(route_snapshot_id) REFERENCES transcription_route_snapshots(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS transcription_track_derivations (
                id TEXT PRIMARY KEY,
                attempt_id TEXT NOT NULL,
                route_snapshot_id TEXT NOT NULL,
                parent_stage_result_id TEXT NOT NULL,
                source_track TEXT NOT NULL,
                derivation_kind TEXT NOT NULL,
                units_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '{}',
                result_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(attempt_id, source_track, derivation_kind),
                FOREIGN KEY(attempt_id) REFERENCES transcription_attempts(id) ON DELETE CASCADE,
                FOREIGN KEY(route_snapshot_id) REFERENCES transcription_route_snapshots(id),
                FOREIGN KEY(parent_stage_result_id)
                    REFERENCES transcription_track_stage_results(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS canonical_transcript_artifacts (
                id TEXT PRIMARY KEY,
                transcript_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL UNIQUE,
                generation INTEGER NOT NULL CHECK(generation > 0),
                route_snapshot_id TEXT NOT NULL,
                stage_result_id TEXT NOT NULL,
                schema_version INTEGER NOT NULL DEFAULT 1,
                artifact_sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(transcript_id, generation),
                FOREIGN KEY(transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE,
                FOREIGN KEY(attempt_id) REFERENCES transcription_attempts(id),
                FOREIGN KEY(route_snapshot_id) REFERENCES transcription_route_snapshots(id),
                FOREIGN KEY(stage_result_id) REFERENCES transcription_stage_results(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS canonical_transcript_segments (
                artifact_id TEXT NOT NULL,
                segment_id TEXT NOT NULL,
                order_index INTEGER NOT NULL CHECK(order_index >= 0),
                source_track TEXT NOT NULL,
                start_ms INTEGER NOT NULL CHECK(start_ms >= 0),
                end_ms INTEGER NOT NULL CHECK(end_ms >= start_ms),
                duration_ms INTEGER NOT NULL CHECK(duration_ms = end_ms - start_ms),
                text TEXT NOT NULL,
                speaker_key TEXT NOT NULL DEFAULT '',
                speaker_label TEXT NOT NULL DEFAULT '',
                timing_origin TEXT NOT NULL,
                speaker_origin TEXT NOT NULL,
                alignment_quality TEXT NOT NULL,
                provider_native_id TEXT NOT NULL DEFAULT '',
                occurrence_index INTEGER NOT NULL DEFAULT 0 CHECK(occurrence_index >= 0),
                PRIMARY KEY(artifact_id, segment_id),
                UNIQUE(artifact_id, order_index),
                FOREIGN KEY(artifact_id) REFERENCES canonical_transcript_artifacts(id)
                    ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS canonical_transcript_heads (
                transcript_id TEXT PRIMARY KEY,
                artifact_id TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK(generation > 0),
                updated_at TEXT NOT NULL,
                FOREIGN KEY(transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE,
                FOREIGN KEY(artifact_id) REFERENCES canonical_transcript_artifacts(id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS canonical_artifact_inputs (
                artifact_id TEXT NOT NULL,
                input_kind TEXT NOT NULL,
                input_id TEXT NOT NULL,
                input_sha256 TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(artifact_id, input_kind, input_id),
                FOREIGN KEY(artifact_id) REFERENCES canonical_transcript_artifacts(id)
                    ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS transcript_artifact_store_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS canonical_transcript_segments_fts USING fts5(
                artifact_id UNINDEXED,
                segment_id UNINDEXED,
                text,
                speaker_label,
                source_track
            )
            """,
            """
            CREATE TRIGGER IF NOT EXISTS trg_canonical_segment_fts_delete
            AFTER DELETE ON canonical_transcript_segments
            BEGIN
                DELETE FROM canonical_transcript_segments_fts
                WHERE rowid = OLD.rowid;
            END
            """,
            """
            CREATE TABLE IF NOT EXISTS transcript_source_assets (
                id TEXT PRIMARY KEY,
                transcript_id TEXT NOT NULL,
                source_track TEXT NOT NULL,
                asset_kind TEXT NOT NULL,
                purpose TEXT NOT NULL,
                state TEXT NOT NULL,
                state_version INTEGER NOT NULL DEFAULT 0 CHECK(state_version >= 0),
                relative_path TEXT NOT NULL DEFAULT '',
                sha256 TEXT NOT NULL,
                byte_count INTEGER NOT NULL CHECK(byte_count >= 0),
                tombstone_reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                purged_at TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(transcript_id) REFERENCES transcripts(id) ON DELETE CASCADE
            )
            """,
            """CREATE INDEX IF NOT EXISTS idx_transcription_attempts_recovery
               ON transcription_attempts(state, lease_expires_at, updated_at)""",
            """CREATE INDEX IF NOT EXISTS idx_transcription_attempts_transcript
               ON transcription_attempts(transcript_id, attempt_number DESC)""",
            """CREATE INDEX IF NOT EXISTS idx_track_stage_results_attempt
               ON transcription_track_stage_results(attempt_id, source_track)""",
            """CREATE INDEX IF NOT EXISTS idx_track_derivations_attempt
               ON transcription_track_derivations(attempt_id, source_track, derivation_kind)""",
            """CREATE INDEX IF NOT EXISTS idx_canonical_segments_timeline
               ON canonical_transcript_segments(artifact_id, start_ms, order_index)""",
            """CREATE INDEX IF NOT EXISTS idx_source_assets_transcript_state
               ON transcript_source_assets(transcript_id, state, purpose)""",
        )
        with self._schema_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for statement in statements:
                    conn.execute(statement)
                version_row = conn.execute(
                    "SELECT value FROM transcript_artifact_store_metadata WHERE key=?",
                    (CANONICAL_SEGMENTS_FTS_SCHEMA_KEY,),
                ).fetchone()
                version = int(version_row[0]) if version_row and str(version_row[0]).isdigit() else 0
                if version != CANONICAL_SEGMENTS_FTS_SCHEMA_VERSION:
                    conn.execute("DROP TRIGGER IF EXISTS trg_canonical_segment_fts_delete")
                    conn.execute("DROP TABLE IF EXISTS canonical_transcript_segments_fts")
                    conn.execute(
                        """CREATE VIRTUAL TABLE canonical_transcript_segments_fts USING fts5(
                               artifact_id UNINDEXED, segment_id UNINDEXED, text,
                               speaker_label, source_track
                           )"""
                    )
                    conn.execute(
                        """INSERT INTO canonical_transcript_segments_fts
                               (rowid,artifact_id,segment_id,text,speaker_label,source_track)
                           SELECT rowid,artifact_id,segment_id,text,speaker_label,source_track
                           FROM canonical_transcript_segments"""
                    )
                    conn.execute(
                        """CREATE TRIGGER trg_canonical_segment_fts_delete
                           AFTER DELETE ON canonical_transcript_segments BEGIN
                             DELETE FROM canonical_transcript_segments_fts WHERE rowid=OLD.rowid;
                           END"""
                    )
                    conn.execute(
                        """INSERT INTO transcript_artifact_store_metadata(key,value) VALUES (?,?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                        (
                            CANONICAL_SEGMENTS_FTS_SCHEMA_KEY,
                            str(CANONICAL_SEGMENTS_FTS_SCHEMA_VERSION),
                        ),
                    )
                segment_count = int(conn.execute("SELECT COUNT(*) FROM canonical_transcript_segments").fetchone()[0])
                fts_count = int(conn.execute("SELECT COUNT(*) FROM canonical_transcript_segments_fts").fetchone()[0])
                missing_fts = conn.execute(
                    """
                    SELECT 1
                    FROM canonical_transcript_segments s
                    LEFT JOIN canonical_transcript_segments_fts f
                      ON f.rowid = s.rowid
                    WHERE f.rowid IS NULL
                    LIMIT 1
                    """
                ).fetchone()
                orphaned_fts = conn.execute(
                    """
                    SELECT 1
                    FROM canonical_transcript_segments_fts f
                    LEFT JOIN canonical_transcript_segments s
                      ON s.rowid = f.rowid
                    WHERE s.rowid IS NULL
                    LIMIT 1
                    """
                ).fetchone()
                if segment_count != fts_count or missing_fts is not None or orphaned_fts is not None:
                    conn.execute("DELETE FROM canonical_transcript_segments_fts")
                    conn.execute(
                        """
                        INSERT INTO canonical_transcript_segments_fts
                            (rowid, artifact_id, segment_id, text, speaker_label, source_track)
                        SELECT rowid, artifact_id, segment_id, text, speaker_label, source_track
                        FROM canonical_transcript_segments
                        """
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    @staticmethod
    def _coerce_segment(value: CanonicalSegmentDraft | StageUnit | Mapping[str, Any]) -> CanonicalSegmentDraft:
        if isinstance(value, CanonicalSegmentDraft):
            return value
        if isinstance(value, StageUnit):
            return CanonicalSegmentDraft(**value.__dict__)
        return CanonicalSegmentDraft(
            source_track=value.get("source_track", value.get("sourceTrack", "")),
            start_ms=value.get("start_ms", value.get("startMs", 0)),
            end_ms=value.get("end_ms", value.get("endMs", 0)),
            text=value.get("text", ""),
            speaker_key=value.get("speaker_key", value.get("speakerKey")),
            speaker_label=value.get("speaker_label", value.get("speakerLabel", "")),
            timing_origin=value.get("timing_origin", value.get("timingOrigin", "provider")),
            speaker_origin=value.get("speaker_origin", value.get("speakerOrigin", "none")),
            alignment_quality=value.get("alignment_quality", value.get("alignmentQuality", "provider_segment")),
            provider_native_id=value.get("provider_native_id", value.get("providerNativeId", "")),
        )

    @classmethod
    def build_stable_segments(
        cls,
        *,
        transcript_id: str,
        artifact_id: str,
        segments: Sequence[CanonicalSegmentDraft | StageUnit | Mapping[str, Any]],
    ) -> tuple[CanonicalSegment, ...]:
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        validated: list[CanonicalSegmentDraft] = []
        for raw in segments:
            value = cls._coerce_segment(raw)
            unit = cls._validated_unit(StageUnit(**value.__dict__))
            validated.append(CanonicalSegmentDraft(**unit.__dict__))
        # Canonical global order. Original position is the final tie-breaker; fully
        # identical rows are indistinguishable, so the resulting id set remains stable.
        ordered = sorted(
            enumerate(validated),
            key=lambda pair: (
                pair[1].start_ms,
                pair[1].end_ms,
                pair[1].source_track,
                _speaker_key(pair[1].speaker_key),
                _normalize_text(pair[1].text),
                pair[1].provider_native_id,
                pair[0],
            ),
        )
        counts: dict[str, int] = {}
        result: list[CanonicalSegment] = []
        for order_index, (_, segment) in enumerate(ordered):
            speaker = _speaker_key(segment.speaker_key)
            normalized_text = _normalize_text(segment.text)
            if segment.provider_native_id:
                identity = _canonical_json(
                    {
                        "transcriptId": transcript_id,
                        "sourceTrack": segment.source_track,
                        "providerNativeId": segment.provider_native_id,
                    }
                )
            else:
                identity = _canonical_json(
                    {
                        "transcriptId": transcript_id,
                        "sourceTrack": segment.source_track,
                        "startMs": segment.start_ms,
                        "endMs": segment.end_ms,
                        "speakerKey": speaker,
                        "text": normalized_text,
                    }
                )
            occurrence = counts.get(identity, 0)
            counts[identity] = occurrence + 1
            stable_material = identity if occurrence == 0 else f"{identity}\n{occurrence}"
            segment_id = f"seg_{_sha256_text(stable_material)[:32]}"
            quality = _alignment_quality(segment.alignment_quality)
            result.append(
                CanonicalSegment(
                    artifact_id=artifact_id,
                    segment_id=segment_id,
                    order_index=order_index,
                    source_track=segment.source_track,
                    start_ms=int(segment.start_ms),
                    end_ms=int(segment.end_ms),
                    duration_ms=int(segment.end_ms) - int(segment.start_ms),
                    text=normalized_text,
                    speaker_key=speaker,
                    speaker_label=segment.speaker_label,
                    timing_origin=segment.timing_origin,
                    speaker_origin=segment.speaker_origin,
                    alignment_quality=quality,
                    provider_native_id=segment.provider_native_id,
                    occurrence_index=occurrence,
                )
            )
        return tuple(result)

    @staticmethod
    def render_legacy_content(segments: Sequence[CanonicalSegment]) -> str:
        lines: list[str] = []
        for segment in segments:
            seconds = segment.start_ms // 1000
            timestamp = f"{seconds // 60}:{seconds % 60:02d}"
            speaker = segment.speaker_label.strip()
            if not speaker and segment.speaker_key != "":
                speaker = f"Speaker {segment.speaker_key}"
            prefix = f"[{timestamp}]"
            lines.append(f"{prefix} {speaker + ': ' if speaker else ''}{segment.text}")
        return "\n".join(lines)

    @staticmethod
    def _head_from_row(row: sqlite3.Row | None) -> CanonicalHead | None:
        if row is None:
            return None
        return CanonicalHead(
            transcript_id=str(row["transcript_id"]),
            artifact_id=str(row["artifact_id"]),
            generation=int(row["generation"]),
            updated_at=str(row["updated_at"]),
        )

    @classmethod
    def _segment_from_row(cls, item: sqlite3.Row) -> CanonicalSegment:
        return CanonicalSegment(
            artifact_id=str(item["artifact_id"]),
            segment_id=str(item["segment_id"]),
            order_index=int(item["order_index"]),
            source_track=str(item["source_track"]),
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            duration_ms=int(item["duration_ms"]),
            text=str(item["text"]),
            speaker_key=str(item["speaker_key"] or ""),
            speaker_label=str(item["speaker_label"] or ""),
            timing_origin=str(item["timing_origin"]),
            speaker_origin=str(item["speaker_origin"]),
            alignment_quality=AlignmentQuality(str(item["alignment_quality"])),
            provider_native_id=str(item["provider_native_id"] or ""),
            occurrence_index=int(item["occurrence_index"]),
        )

    @classmethod
    def _artifact_from_row(
        cls, conn: sqlite3.Connection, row: sqlite3.Row, *, include_segments: bool = True
    ) -> CanonicalArtifact:
        segment_rows = (
            conn.execute(
                "SELECT * FROM canonical_transcript_segments WHERE artifact_id = ? ORDER BY order_index",
                (row["id"],),
            ).fetchall()
            if include_segments
            else []
        )
        segments = tuple(cls._segment_from_row(item) for item in segment_rows)
        return CanonicalArtifact(
            id=str(row["id"]),
            transcript_id=str(row["transcript_id"]),
            attempt_id=str(row["attempt_id"]),
            generation=int(row["generation"]),
            route_snapshot_id=str(row["route_snapshot_id"]),
            stage_result_id=str(row["stage_result_id"]),
            schema_version=int(row["schema_version"]),
            artifact_sha256=str(row["artifact_sha256"]),
            created_at=str(row["created_at"]),
            segments=segments,
        )

    def get_head(self, transcript_id: str) -> CanonicalHead | None:
        row = (
            self._connect()
            .execute("SELECT * FROM canonical_transcript_heads WHERE transcript_id = ?", (transcript_id,))
            .fetchone()
        )
        return self._head_from_row(row)

    def get_artifact(self, artifact_id: str) -> CanonicalArtifact | None:
        conn = self._connect()
        row = conn.execute("SELECT * FROM canonical_transcript_artifacts WHERE id = ?", (artifact_id,)).fetchone()
        return self._artifact_from_row(conn, row) if row else None

    def _tray_content(self, conn: sqlite3.Connection, transcript_id: str, *, preview: bool) -> str:
        """Read the current head inside the caller's snapshot; never use a history cache."""
        head = conn.execute(
            "SELECT artifact_id FROM canonical_transcript_heads WHERE transcript_id = ?", (transcript_id,)
        ).fetchone()
        if head is not None:
            artifact_row = conn.execute(
                "SELECT * FROM canonical_transcript_artifacts WHERE id = ? AND transcript_id = ?",
                (head["artifact_id"], transcript_id),
            ).fetchone()
            if artifact_row is None:
                raise ArtifactNotFound("Current transcript artifact is unavailable")
            if preview:
                rows = conn.execute(
                    "SELECT substr(CAST(text AS BLOB), 1, 2048) AS text FROM canonical_transcript_segments "
                    "WHERE artifact_id = ? ORDER BY order_index LIMIT 16",
                    (head["artifact_id"],),
                ).fetchall()
                return " ".join(bytes(row["text"] or b"").decode("utf-8", errors="ignore") for row in rows)
            return self.render_legacy_content(self._artifact_from_row(conn, artifact_row).segments)
        # Live Mic and pre-artifact history have no canonical head. Their durable
        # content is authoritative; the stored preview/title may be obsolete.
        # SQLite TEXT substr stops at embedded NUL; slice UTF-8 bytes so a
        # control character cannot hide otherwise useful preview words.
        column = "substr(CAST(content AS BLOB), 1, 2048)" if preview else "content"
        row = conn.execute(f"SELECT {column} AS content FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()
        if preview:
            return bytes(row["content"] or b"").decode("utf-8", errors="ignore") if row is not None else ""
        return str(row["content"] or "") if row is not None else ""

    def list_recent_for_tray(self, limit: int = 8) -> dict[str, Any]:
        """Bounded completed-only metadata and plain previews from one durable snapshot."""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT id, type, date, duration, created_at FROM transcripts WHERE status = 'completed' "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                (max(1, min(8, limit)),),
            ).fetchall()
            items = []
            for row in rows:
                unavailable = False
                try:
                    content = self._tray_content(conn, row["id"], preview=True)
                    normalized = self._normalize_tray_preview(content)
                    if not normalized:
                        # A bounded prefix can be whitespace/control-only while
                        # later content is usable. Only this unusual case needs a
                        # full read; normal history never materializes long text.
                        normalized = self._normalize_tray_preview(self._tray_content(conn, row["id"], preview=False))
                except ArtifactNotFound:
                    # Keep other rows usable without substituting a stale legacy
                    # projection for this record's missing or mismatched head.
                    normalized = ""
                    unavailable = True
                preview = normalized if len(normalized) <= 72 else normalized[:71].rstrip() + "…"
                items.append(
                    {
                        "id": row["id"],
                        "type": row["type"],
                        "status": "completed",
                        "date": row["date"],
                        "duration": row["duration"],
                        "createdAt": row["created_at"],
                        "preview": preview,
                        "contentAvailable": bool(normalized),
                        "contentUnavailable": unavailable,
                    }
                )
            return {"items": items}
        finally:
            conn.rollback()

    @staticmethod
    def _normalize_tray_preview(content: str) -> str:
        safe = "".join(
            ch
            for ch in unicodedata.normalize("NFKC", content)
            if ch.isspace() or not unicodedata.category(ch).startswith("C")
        )
        return " ".join(safe.split())

    def read_for_tray_copy(self, transcript_id: str) -> dict[str, Any] | None:
        """Resolve a visible ID again at copy time, including deletion/final-state checks."""
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            row = conn.execute("SELECT status FROM transcripts WHERE id = ?", (transcript_id,)).fetchone()
            if row is None:
                return None
            status = str(row["status"])
            content = self._tray_content(conn, transcript_id, preview=False) if status == "completed" else ""
            return {"id": transcript_id, "status": status, "content": content}
        finally:
            conn.rollback()

    def promote_completed_projection_duration(
        self,
        transcript_id: str,
        *,
        expected_attempt_id: str,
        expected_artifact_id: str,
        duration: str,
    ) -> bool:
        """Fill only a legacy placeholder owned by one exact completed head."""

        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        expected_attempt_id = _safe_scalar(expected_attempt_id, field_name="expected_attempt_id")
        expected_artifact_id = _safe_scalar(expected_artifact_id, field_name="expected_artifact_id")
        promoted_duration = _positive_duration_label(duration)
        placeholders = {"", "--:--", "00:00", "0:00:00", "00:00:00"}
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT t.status, t.duration, h.artifact_id, a.attempt_id, p.state
                FROM transcripts t
                JOIN canonical_transcript_heads h ON h.transcript_id = t.id
                JOIN canonical_transcript_artifacts a
                  ON a.id = h.artifact_id AND a.transcript_id = t.id
                JOIN transcription_attempts p
                  ON p.id = a.attempt_id AND p.transcript_id = t.id
                WHERE t.id = ?
                """,
                (transcript_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"] or "").strip().lower() != "completed"
                or str(row["artifact_id"] or "") != expected_artifact_id
                or str(row["attempt_id"] or "") != expected_attempt_id
                or str(row["state"] or "") != AttemptState.COMPLETED.value
            ):
                conn.rollback()
                return False
            current_duration = str(row["duration"] or "").strip()
            if current_duration not in placeholders:
                conn.rollback()
                return True
            cursor = conn.execute(
                """
                UPDATE transcripts
                SET duration = ?, updated_at = ?
                WHERE id = ? AND status = 'completed' AND duration = ?
                """,
                (
                    promoted_duration,
                    _now_iso(),
                    transcript_id,
                    current_duration,
                ),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Completed compatibility duration promotion CAS lost.")
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise

    def search_canonical_segments(
        self,
        transcript_id: str,
        query: str,
        *,
        artifact_id: str = "",
        limit: int = 50,
    ) -> tuple[CanonicalSegment, ...]:
        """Search one transcript artifact while preserving stable segment ids."""
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        expression = _fts_query(query)
        if not expression or limit <= 0:
            return ()
        limit = min(int(limit), 200)
        conn = self._connect()
        selected_artifact_id = str(artifact_id or "").strip()
        if selected_artifact_id:
            belongs = conn.execute(
                "SELECT 1 FROM canonical_transcript_artifacts WHERE id = ? AND transcript_id = ?",
                (selected_artifact_id, transcript_id),
            ).fetchone()
            if belongs is None:
                return ()
        else:
            head = self.get_head(transcript_id)
            if head is None:
                return ()
            selected_artifact_id = head.artifact_id
        rows = conn.execute(
            """
            SELECT s.*
            FROM canonical_transcript_segments_fts f
            JOIN canonical_transcript_segments s
              ON s.artifact_id = f.artifact_id AND s.segment_id = f.segment_id
            WHERE canonical_transcript_segments_fts MATCH ?
              AND s.artifact_id = ?
            ORDER BY bm25(canonical_transcript_segments_fts), s.order_index
            LIMIT ?
            """,
            (expression, selected_artifact_id, limit),
        ).fetchall()
        return tuple(self._segment_from_row(row) for row in rows)

    def commit_canonical_artifact(
        self,
        attempt_id: str,
        *,
        expected_attempt_version: int,
        expected_head_generation: int,
        segments: Sequence[CanonicalSegmentDraft | StageUnit | Mapping[str, Any]],
        duration: str,
        inputs: Iterable[ArtifactInputDraft] = (),
        lease_owner: str = "",
        artifact_id: str | None = None,
    ) -> CanonicalCommitResult:
        artifact_id = _safe_scalar(artifact_id or uuid4().hex, field_name="artifact_id")
        compatibility_duration = _safe_scalar(duration, field_name="duration")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempt_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if attempt_row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            attempt = self._attempt_from_row(attempt_row)
            existing_artifact_row = conn.execute(
                "SELECT * FROM canonical_transcript_artifacts WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if existing_artifact_row is not None:
                artifact = self._artifact_from_row(conn, existing_artifact_row)
                head = self._head_from_row(
                    conn.execute(
                        "SELECT * FROM canonical_transcript_heads WHERE transcript_id = ?",
                        (attempt.transcript_id,),
                    ).fetchone()
                )
                if attempt.state != AttemptState.COMPLETED or head is None or head.artifact_id != artifact.id:
                    raise ArtifactConflict("Attempt artifact exists without a matching completed head.")
                conn.commit()
                return CanonicalCommitResult(
                    artifact=artifact,
                    head=head,
                    attempt=attempt,
                    committed=True,
                    superseded=False,
                )
            if attempt.state == AttemptState.SUPERSEDED:
                head = self._head_from_row(
                    conn.execute(
                        "SELECT * FROM canonical_transcript_heads WHERE transcript_id = ?",
                        (attempt.transcript_id,),
                    ).fetchone()
                )
                conn.commit()
                return CanonicalCommitResult(None, head, attempt, False, True)
            if attempt.state != AttemptState.COMMITTING or attempt.state_version != expected_attempt_version:
                raise ArtifactConflict("Attempt is not the expected committing generation.")
            self._require_lease(attempt_row, lease_owner, now=_now())
            if attempt.expected_head_generation != int(expected_head_generation):
                raise ArtifactConflict("Commit generation differs from the frozen attempt route.")
            snapshot_row = conn.execute(
                "SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            stage_row = conn.execute(
                "SELECT * FROM transcription_stage_results WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if snapshot_row is None or stage_row is None:
                raise ArtifactConflict("Canonical commit requires frozen route and stage result.")
            snapshot = self._snapshot_from_row(snapshot_row)
            stage = self._stage_from_row(stage_row)
            self._verify_stage_result(stage, snapshot)
            head_row = conn.execute(
                "SELECT * FROM canonical_transcript_heads WHERE transcript_id = ?",
                (attempt.transcript_id,),
            ).fetchone()
            current_head = self._head_from_row(head_row)
            current_generation = current_head.generation if current_head else 0
            now = _now_iso()
            if current_generation != int(expected_head_generation):
                cursor = conn.execute(
                    """
                    UPDATE transcription_attempts
                    SET state = ?, state_version = state_version + 1, lease_owner = '',
                        lease_expires_at = '', updated_at = ?, finished_at = ?
                    WHERE id = ? AND state = ? AND state_version = ?
                    """,
                    (
                        AttemptState.SUPERSEDED.value,
                        now,
                        now,
                        attempt_id,
                        AttemptState.COMMITTING.value,
                        expected_attempt_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ArtifactConflict("Stale commit lost its attempt CAS.")
                persisted = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
                conn.commit()
                return CanonicalCommitResult(
                    artifact=None,
                    head=current_head,
                    attempt=self._attempt_from_row(persisted),
                    committed=False,
                    superseded=True,
                )

            stable_segments = self.build_stable_segments(
                transcript_id=attempt.transcript_id,
                artifact_id=artifact_id,
                segments=segments,
            )
            if not stable_segments:
                raise ValueError("Canonical artifacts require at least one segment.")
            automatic_inputs = [
                ArtifactInputDraft("route_snapshot", snapshot.id, snapshot.snapshot_sha256),
                ArtifactInputDraft("stage_result", stage.id, stage.result_sha256),
            ]
            normalized_inputs: list[ArtifactInputDraft] = []
            seen_inputs: set[tuple[str, str]] = set()
            for raw_input in [*automatic_inputs, *list(inputs)]:
                kind = _safe_scalar(raw_input.input_kind, field_name="input_kind")
                input_id = _safe_scalar(raw_input.input_id, field_name="input_id")
                _validate_safe_persisted_json({"inputId": input_id}, field_name=f"artifact_input.{kind}")
                digest = _require_sha256(raw_input.input_sha256, field_name="input_sha256")
                metadata = _validate_safe_persisted_json(
                    dict(raw_input.metadata), field_name=f"artifact_input.{kind}.metadata"
                )
                key = (kind, input_id)
                if key in seen_inputs:
                    raise ValueError("Canonical artifact inputs must be unique.")
                seen_inputs.add(key)
                normalized_inputs.append(ArtifactInputDraft(kind, input_id, digest, metadata))
            generation = int(expected_head_generation) + 1
            segment_payload = [
                {
                    "segmentId": item.segment_id,
                    "orderIndex": item.order_index,
                    "sourceTrack": item.source_track,
                    "startMs": item.start_ms,
                    "endMs": item.end_ms,
                    "text": item.text,
                    "speakerKey": item.speaker_key,
                    "speakerLabel": item.speaker_label,
                    "timingOrigin": item.timing_origin,
                    "speakerOrigin": item.speaker_origin,
                    "alignmentQuality": item.alignment_quality.value,
                    "providerNativeId": item.provider_native_id,
                }
                for item in stable_segments
            ]
            input_payload = [
                {
                    "kind": item.input_kind,
                    "id": item.input_id,
                    "sha256": item.input_sha256,
                    "metadata": dict(item.metadata),
                }
                for item in normalized_inputs
            ]
            artifact_digest = _sha256_text(
                _canonical_json(
                    {
                        "transcriptId": attempt.transcript_id,
                        "generation": generation,
                        "routeSnapshotSha256": snapshot.snapshot_sha256,
                        "stageResultSha256": stage.result_sha256,
                        "segments": segment_payload,
                        "inputs": input_payload,
                    }
                )
            )
            if conn.execute("SELECT 1 FROM transcripts WHERE id = ?", (attempt.transcript_id,)).fetchone() is None:
                raise ArtifactNotFound("Compatibility transcript disappeared before commit.")
            conn.execute(
                """
                INSERT INTO canonical_transcript_artifacts
                    (id, transcript_id, attempt_id, generation, route_snapshot_id,
                     stage_result_id, schema_version, artifact_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    artifact_id,
                    attempt.transcript_id,
                    attempt_id,
                    generation,
                    snapshot.id,
                    stage.id,
                    artifact_digest,
                    now,
                ),
            )
            conn.executemany(
                """
                INSERT INTO canonical_transcript_segments
                    (artifact_id, segment_id, order_index, source_track, start_ms, end_ms,
                     duration_ms, text, speaker_key, speaker_label, timing_origin,
                     speaker_origin, alignment_quality, provider_native_id, occurrence_index)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        item.artifact_id,
                        item.segment_id,
                        item.order_index,
                        item.source_track,
                        item.start_ms,
                        item.end_ms,
                        item.duration_ms,
                        item.text,
                        item.speaker_key,
                        item.speaker_label,
                        item.timing_origin,
                        item.speaker_origin,
                        item.alignment_quality.value,
                        item.provider_native_id,
                        item.occurrence_index,
                    )
                    for item in stable_segments
                ],
            )
            conn.execute(
                """
                INSERT INTO canonical_transcript_segments_fts
                    (rowid, artifact_id, segment_id, text, speaker_label, source_track)
                SELECT rowid, artifact_id, segment_id, text, speaker_label, source_track
                FROM canonical_transcript_segments WHERE artifact_id = ?
                """,
                (artifact_id,),
            )
            conn.executemany(
                """
                INSERT INTO canonical_artifact_inputs
                    (artifact_id, input_kind, input_id, input_sha256, metadata_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        artifact_id,
                        item.input_kind,
                        item.input_id,
                        item.input_sha256,
                        _canonical_json(dict(item.metadata)),
                    )
                    for item in normalized_inputs
                ],
            )
            self._fault("after_artifact_rows", conn)
            if current_head is None:
                head_cursor = conn.execute(
                    """
                    INSERT INTO canonical_transcript_heads
                        (transcript_id, artifact_id, generation, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(transcript_id) DO NOTHING
                    """,
                    (attempt.transcript_id, artifact_id, generation, now),
                )
            else:
                head_cursor = conn.execute(
                    """
                    UPDATE canonical_transcript_heads
                    SET artifact_id = ?, generation = ?, updated_at = ?
                    WHERE transcript_id = ? AND generation = ?
                    """,
                    (
                        artifact_id,
                        generation,
                        now,
                        attempt.transcript_id,
                        expected_head_generation,
                    ),
                )
            if head_cursor.rowcount != 1:
                raise ArtifactConflict("Canonical head CAS lost.")
            legacy_content = self.render_legacy_content(stable_segments)
            legacy_cursor = conn.execute(
                """
                UPDATE transcripts
                SET content = ?, preview = ?, duration = ?, status = 'completed', step = '', updated_at = ?
                WHERE id = ?
                """,
                (
                    legacy_content,
                    _preview(legacy_content),
                    compatibility_duration,
                    now,
                    attempt.transcript_id,
                ),
            )
            if legacy_cursor.rowcount != 1:
                raise ArtifactConflict("Compatibility transcript projection CAS lost.")
            fts_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transcripts_fts'"
            ).fetchone()
            if fts_exists is not None:
                conn.execute("DELETE FROM transcripts_fts WHERE id = ?", (attempt.transcript_id,))
                conn.execute(
                    """
                    INSERT INTO transcripts_fts(rowid, id, title, content, summary, channel)
                    SELECT rowid, id, title, content, summary, channel
                    FROM transcripts WHERE id = ?
                    """,
                    (attempt.transcript_id,),
                )
            complete_cursor = conn.execute(
                """
                UPDATE transcription_attempts
                SET state = ?, state_version = state_version + 1,
                    canonical_artifact_id = ?, lease_owner = '', lease_expires_at = '',
                    updated_at = ?, finished_at = ?
                WHERE id = ? AND state = ? AND state_version = ?
                """,
                (
                    AttemptState.COMPLETED.value,
                    artifact_id,
                    now,
                    now,
                    attempt_id,
                    AttemptState.COMMITTING.value,
                    expected_attempt_version,
                ),
            )
            if complete_cursor.rowcount != 1:
                raise ArtifactConflict("Attempt completion CAS lost.")
            self._fault("before_canonical_commit", conn)
            artifact_row = conn.execute(
                "SELECT * FROM canonical_transcript_artifacts WHERE id = ?", (artifact_id,)
            ).fetchone()
            head_row = conn.execute(
                "SELECT * FROM canonical_transcript_heads WHERE transcript_id = ?",
                (attempt.transcript_id,),
            ).fetchone()
            completed_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            conn.commit()
            return CanonicalCommitResult(
                artifact=self._artifact_from_row(conn, artifact_row),
                head=self._head_from_row(head_row),
                attempt=self._attempt_from_row(completed_row),
                committed=True,
                superseded=False,
            )
        except Exception:
            conn.rollback()
            raise

    def add_source_asset(
        self,
        *,
        transcript_id: str,
        source_track: str,
        asset_kind: str,
        purpose: str,
        relative_path: str,
        sha256: str,
        byte_count: int,
        asset_id: str | None = None,
    ) -> SourceAsset:
        asset_id = _safe_scalar(asset_id or uuid4().hex, field_name="asset_id")
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        source_track = _safe_scalar(source_track, field_name="source_track")
        asset_kind = _safe_scalar(asset_kind, field_name="asset_kind")
        purpose = _safe_scalar(purpose, field_name="purpose")
        relative_path = _relative_runtime_path(relative_path)
        sha256 = _require_sha256(sha256, field_name="sha256")
        if isinstance(byte_count, bool) or int(byte_count) != byte_count or int(byte_count) < 0:
            raise ValueError("byte_count must be a non-negative integer.")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM transcript_source_assets WHERE id = ?", (asset_id,)).fetchone()
            if existing is not None:
                asset = self._asset_from_row(existing)
                expected = (
                    transcript_id,
                    source_track,
                    asset_kind,
                    purpose,
                    relative_path,
                    sha256,
                    int(byte_count),
                )
                actual = (
                    asset.transcript_id,
                    asset.source_track,
                    asset.asset_kind,
                    asset.purpose,
                    asset.relative_path,
                    asset.sha256,
                    asset.byte_count,
                )
                if actual != expected:
                    raise ArtifactConflict("Source asset id is already bound to different data.")
                conn.commit()
                return asset
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO transcript_source_assets
                    (id, transcript_id, source_track, asset_kind, purpose, state,
                     state_version, relative_path, sha256, byte_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                """,
                (
                    asset_id,
                    transcript_id,
                    source_track,
                    asset_kind,
                    purpose,
                    SourceAssetState.AVAILABLE.value,
                    relative_path,
                    sha256,
                    int(byte_count),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM transcript_source_assets WHERE id = ?", (asset_id,)).fetchone()
            conn.commit()
            return self._asset_from_row(row)
        except Exception:
            conn.rollback()
            raise

    def get_source_asset(self, asset_id: str) -> SourceAsset | None:
        row = self._connect().execute("SELECT * FROM transcript_source_assets WHERE id = ?", (asset_id,)).fetchone()
        return self._asset_from_row(row) if row else None

    def list_source_assets(self, transcript_id: str) -> tuple[SourceAsset, ...]:
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        rows = (
            self._connect()
            .execute(
                """
            SELECT * FROM transcript_source_assets
            WHERE transcript_id = ?
            ORDER BY created_at ASC, id ASC
            """,
                (transcript_id,),
            )
            .fetchall()
        )
        return tuple(self._asset_from_row(row) for row in rows)

    def list_source_assets_by_state(
        self,
        state: SourceAssetState,
        *,
        purpose: str | None = None,
        limit: int = 250,
    ) -> tuple[SourceAsset, ...]:
        """Return bounded maintenance work without exposing local paths publicly."""
        if not isinstance(state, SourceAssetState):
            state = SourceAssetState(str(state))
        if isinstance(limit, bool) or int(limit) != limit or not 1 <= int(limit) <= 10_000:
            raise ValueError("limit must be an integer between 1 and 10000.")
        params: list[Any] = [state.value]
        purpose_clause = ""
        if purpose is not None:
            purpose_clause = " AND purpose = ?"
            params.append(_safe_scalar(purpose, field_name="purpose"))
        params.append(int(limit))
        rows = (
            self._connect()
            .execute(
                f"""
            SELECT * FROM transcript_source_assets
            WHERE state = ?{purpose_clause}
            ORDER BY updated_at ASC, id ASC
            LIMIT ?
            """,
                tuple(params),
            )
            .fetchall()
        )
        return tuple(self._asset_from_row(row) for row in rows)

    def mark_source_asset_purge_pending(self, asset_id: str, *, expected_version: int) -> SourceAsset:
        return self._transition_asset(
            asset_id,
            expected_state=SourceAssetState.AVAILABLE,
            expected_version=expected_version,
            new_state=SourceAssetState.PURGE_PENDING,
        )

    def mark_source_asset_purged(
        self,
        asset_id: str,
        *,
        expected_version: int,
        tombstone_reason: str,
    ) -> SourceAsset:
        reason = _safe_scalar(tombstone_reason, field_name="tombstone_reason")
        return self._transition_asset(
            asset_id,
            expected_state=SourceAssetState.PURGE_PENDING,
            expected_version=expected_version,
            new_state=SourceAssetState.PURGED,
            tombstone_reason=reason,
        )

    def _transition_asset(
        self,
        asset_id: str,
        *,
        expected_state: SourceAssetState,
        expected_version: int,
        new_state: SourceAssetState,
        tombstone_reason: str = "",
    ) -> SourceAsset:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM transcript_source_assets WHERE id = ?", (asset_id,)).fetchone()
            if row is None:
                raise ArtifactNotFound(f"Source asset {asset_id!r} does not exist.")
            current = self._asset_from_row(row)
            if current.state != expected_state or current.state_version != expected_version:
                raise ArtifactConflict("Source asset state/version CAS lost.")
            now = _now_iso()
            cursor = conn.execute(
                """
                UPDATE transcript_source_assets
                SET state = ?, state_version = state_version + 1,
                    relative_path = CASE WHEN ? THEN '' ELSE relative_path END,
                    tombstone_reason = ?, updated_at = ?,
                    purged_at = CASE WHEN ? THEN ? ELSE purged_at END
                WHERE id = ? AND state = ? AND state_version = ?
                """,
                (
                    new_state.value,
                    int(new_state == SourceAssetState.PURGED),
                    tombstone_reason,
                    now,
                    int(new_state == SourceAssetState.PURGED),
                    now,
                    asset_id,
                    expected_state.value,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Source asset state/version CAS lost.")
            persisted = conn.execute("SELECT * FROM transcript_source_assets WHERE id = ?", (asset_id,)).fetchone()
            conn.commit()
            return self._asset_from_row(persisted)
        except Exception:
            conn.rollback()
            raise
