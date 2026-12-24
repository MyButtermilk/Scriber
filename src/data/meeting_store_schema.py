"""Schema initialization, FTS migrations, and crash recovery mixin for MeetingStore."""

from __future__ import annotations

import hashlib
import sqlite3
import sys
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src import database as db
from src.data.meeting_store_models import (
    ALIGNMENT_QUALITIES,
    MEETING_AUDIO_SPEAKER_LABEL,
    MEETING_OUTPUTS_FTS_SCHEMA_KEY,
    MEETING_OUTPUTS_FTS_SCHEMA_VERSION,
    MEETING_SEGMENTS_FTS_SCHEMA_KEY,
    MEETING_SEGMENTS_FTS_SCHEMA_VERSION,
    TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION,
    _action_semantic_key,
    _json,
    _loads,
    _stable_meeting_speaker_id,
)


def _utc_now() -> str:
    ms = sys.modules.get("src.data.meeting_store")
    if ms is not None and hasattr(ms, "_utc_now"):
        return str(ms._utc_now())
    return datetime.now(UTC).isoformat()


class _MeetingStoreSchemaMixin:
    if TYPE_CHECKING:
        _db_path: Any

        def _write_segments(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]: ...

        def _meeting(self, row: sqlite3.Row) -> dict[str, Any]: ...

    @staticmethod
    def _ensure_meeting_segments_fts(conn: sqlite3.Connection) -> None:
        """Migrate and repair the segment FTS index without identifier scans."""
        version_row = conn.execute(
            "SELECT value FROM meeting_store_metadata WHERE key=?",
            (MEETING_SEGMENTS_FTS_SCHEMA_KEY,),
        ).fetchone()
        version = int(version_row[0]) if version_row and str(version_row[0]).isdigit() else 0
        if version != MEETING_SEGMENTS_FTS_SCHEMA_VERSION:
            for trigger in (
                "meeting_segments_fts_insert",
                "meeting_segments_fts_update",
                "meeting_segments_fts_delete",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE IF EXISTS meeting_segments_fts")
            conn.execute(
                """CREATE VIRTUAL TABLE meeting_segments_fts USING fts5(
                       meeting_id, segment_id UNINDEXED, revision,
                       text, speaker_label, tokenize='unicode61'
                   )"""
            )
            conn.execute(
                """INSERT INTO meeting_segments_fts
                       (rowid,meeting_id,segment_id,revision,text,speaker_label)
                   SELECT rowid,meeting_id,id,revision,text,speaker_label
                   FROM meeting_segments"""
            )

            conn.execute(
                """CREATE TRIGGER meeting_segments_fts_insert
                   AFTER INSERT ON meeting_segments BEGIN
                     INSERT INTO meeting_segments_fts
                       (rowid,meeting_id,segment_id,revision,text,speaker_label)
                     VALUES (new.rowid,new.meeting_id,new.id,new.revision,new.text,new.speaker_label);
                   END"""
            )
            conn.execute(
                """CREATE TRIGGER meeting_segments_fts_update
                   AFTER UPDATE OF id,meeting_id,revision,text,speaker_label ON meeting_segments BEGIN
                     DELETE FROM meeting_segments_fts WHERE rowid=old.rowid;
                     INSERT INTO meeting_segments_fts
                       (rowid,meeting_id,segment_id,revision,text,speaker_label)
                     VALUES (new.rowid,new.meeting_id,new.id,new.revision,new.text,new.speaker_label);
                   END"""
            )
            conn.execute(
                """CREATE TRIGGER meeting_segments_fts_delete
                   AFTER DELETE ON meeting_segments BEGIN
                     DELETE FROM meeting_segments_fts WHERE rowid=old.rowid;
                   END"""
            )
            conn.execute(
                """INSERT INTO meeting_store_metadata(key,value) VALUES (?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (MEETING_SEGMENTS_FTS_SCHEMA_KEY, str(MEETING_SEGMENTS_FTS_SCHEMA_VERSION)),
            )

        segment_count = int(conn.execute("SELECT COUNT(*) FROM meeting_segments").fetchone()[0])
        # One small _docsize row per document, without loading the segment text.
        fts_count = int(conn.execute("SELECT COUNT(*) FROM meeting_segments_fts_docsize").fetchone()[0])
        needs_rebuild = segment_count != fts_count
        if not needs_rebuild:
            # Walk the timeline index, whose rowids mostly ascend. SQLite would pick
            # the random segment ids and look up the index rows all over the file.
            missing = conn.execute(
                """SELECT 1 FROM meeting_segments s INDEXED BY idx_meeting_segments_timeline
                   LEFT JOIN meeting_segments_fts_docsize f ON f.id=s.rowid
                   WHERE f.id IS NULL LIMIT 1"""
            ).fetchone()
            # Both tables have unique integer primary keys (rowid). When counts
            # match and every base rowid exists in FTS, no orphaned FTS rowid can
            # exist, so the reverse join is mathematically unnecessary.
            needs_rebuild = missing is not None
        if needs_rebuild:
            conn.execute("DELETE FROM meeting_segments_fts")
            conn.execute(
                """INSERT INTO meeting_segments_fts
                       (rowid,meeting_id,segment_id,revision,text,speaker_label)
                   SELECT rowid,meeting_id,id,revision,text,speaker_label
                   FROM meeting_segments"""
            )

    @staticmethod
    def _ensure_meeting_outputs_fts(conn: sqlite3.Connection) -> None:
        """Migrate and repair the output FTS index with rowid joins only."""
        version_row = conn.execute(
            "SELECT value FROM meeting_store_metadata WHERE key=?",
            (MEETING_OUTPUTS_FTS_SCHEMA_KEY,),
        ).fetchone()
        version = int(version_row[0]) if version_row and str(version_row[0]).isdigit() else 0
        schema_objects = {
            str(row[0])
            for row in conn.execute(
                """SELECT name FROM sqlite_master
                   WHERE name IN ('meeting_outputs_fts','meeting_outputs_fts_insert',
                                  'meeting_outputs_fts_update','meeting_outputs_fts_delete')"""
            ).fetchall()
        }
        if version != MEETING_OUTPUTS_FTS_SCHEMA_VERSION or len(schema_objects) != 4:
            for trigger in (
                "meeting_outputs_fts_insert",
                "meeting_outputs_fts_update",
                "meeting_outputs_fts_delete",
            ):
                conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            conn.execute("DROP TABLE IF EXISTS meeting_outputs_fts")
            conn.execute(
                """CREATE VIRTUAL TABLE meeting_outputs_fts USING fts5(
                       meeting_id UNINDEXED, output_id UNINDEXED, kind UNINDEXED,
                       payload, tokenize='unicode61'
                   )"""
            )
            conn.execute(
                """INSERT INTO meeting_outputs_fts(rowid,meeting_id,output_id,kind,payload)
                   SELECT rowid,meeting_id,id,kind,payload_json FROM meeting_outputs"""
            )
            conn.execute(
                """CREATE TRIGGER meeting_outputs_fts_insert
                   AFTER INSERT ON meeting_outputs BEGIN
                     INSERT INTO meeting_outputs_fts(rowid,meeting_id,output_id,kind,payload)
                     VALUES (new.rowid,new.meeting_id,new.id,new.kind,new.payload_json);
                   END"""
            )
            conn.execute(
                """CREATE TRIGGER meeting_outputs_fts_update
                   AFTER UPDATE OF payload_json,kind,meeting_id ON meeting_outputs BEGIN
                     DELETE FROM meeting_outputs_fts WHERE rowid=old.rowid;
                     INSERT INTO meeting_outputs_fts(rowid,meeting_id,output_id,kind,payload)
                     VALUES (new.rowid,new.meeting_id,new.id,new.kind,new.payload_json);
                   END"""
            )
            conn.execute(
                """CREATE TRIGGER meeting_outputs_fts_delete
                   AFTER DELETE ON meeting_outputs BEGIN
                     DELETE FROM meeting_outputs_fts WHERE rowid=old.rowid;
                   END"""
            )
            conn.execute(
                """INSERT INTO meeting_store_metadata(key,value) VALUES (?,?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (MEETING_OUTPUTS_FTS_SCHEMA_KEY, str(MEETING_OUTPUTS_FTS_SCHEMA_VERSION)),
            )
            return

        output_count = int(conn.execute("SELECT COUNT(*) FROM meeting_outputs").fetchone()[0])
        fts_count = int(conn.execute("SELECT COUNT(*) FROM meeting_outputs_fts").fetchone()[0])
        missing = conn.execute(
            """SELECT 1 FROM meeting_outputs o
               LEFT JOIN meeting_outputs_fts f ON f.rowid=o.rowid
               WHERE f.rowid IS NULL LIMIT 1"""
        ).fetchone()
        stale = conn.execute(
            """SELECT 1 FROM meeting_outputs_fts f
               LEFT JOIN meeting_outputs o ON o.rowid=f.rowid
               WHERE o.rowid IS NULL OR f.output_id IS NOT o.id LIMIT 1"""
        ).fetchone()
        if output_count == fts_count and missing is None and stale is None:
            return
        # Incremental, linear repair: drop orphaned or misattributed rows, then
        # add exactly the base rows that have no index row.
        if stale is not None:
            conn.execute(
                """DELETE FROM meeting_outputs_fts WHERE rowid IN (
                     SELECT f.rowid FROM meeting_outputs_fts f
                     LEFT JOIN meeting_outputs o ON o.rowid=f.rowid
                     WHERE o.rowid IS NULL OR f.output_id IS NOT o.id
                   )"""
            )
        conn.execute(
            """INSERT INTO meeting_outputs_fts(rowid,meeting_id,output_id,kind,payload)
               SELECT o.rowid,o.meeting_id,o.id,o.kind,o.payload_json FROM meeting_outputs o
               LEFT JOIN meeting_outputs_fts f ON f.rowid=o.rowid
               WHERE f.rowid IS NULL"""
        )

    @staticmethod
    def _backfill_canonical_system_speaker(conn: sqlite3.Connection) -> None:
        """Give legacy unlabeled system rows one renameable local speaker."""
        meeting_ids = [
            str(row["meeting_id"])
            for row in conn.execute(
                """SELECT DISTINCT meeting_id FROM meeting_segments
                   WHERE revision='canonical' AND source='system'
                     AND trim(speaker_label)=''
                     AND (speaker_id IS NULL OR trim(speaker_id)='')"""
            ).fetchall()
        ]
        now = _utc_now()
        for meeting_id in meeting_ids:
            speaker_id = _stable_meeting_speaker_id(
                meeting_id,
                "canonical",
                "system",
                MEETING_AUDIO_SPEAKER_LABEL,
            )
            conn.execute(
                """INSERT INTO meeting_speakers
                   (id,meeting_id,label,display_name,source_hint,profile_id,confidence,
                    created_at,updated_at)
                   VALUES (?,?,?,?,?,NULL,NULL,?,?)
                   ON CONFLICT(id) DO NOTHING""",
                (
                    speaker_id,
                    meeting_id,
                    MEETING_AUDIO_SPEAKER_LABEL,
                    MEETING_AUDIO_SPEAKER_LABEL,
                    "system",
                    now,
                    now,
                ),
            )
            speaker = conn.execute(
                """SELECT label,display_name FROM meeting_speakers
                   WHERE meeting_id=? AND id=?""",
                (meeting_id, speaker_id),
            ).fetchone()
            if speaker is None:
                # A primary-key collision across Meetings is practically
                # impossible, but must not link a segment to another Meeting.
                continue
            display_name = str(speaker["display_name"] or speaker["label"] or MEETING_AUDIO_SPEAKER_LABEL)
            conn.execute(
                """UPDATE meeting_segments SET speaker_id=?,speaker_label=?
                   WHERE meeting_id=? AND revision='canonical' AND source='system'
                     AND trim(speaker_label)=''
                     AND (speaker_id IS NULL OR trim(speaker_id)='')""",
                (speaker_id, display_name, meeting_id),
            )

    @staticmethod
    def _ensure_meeting_notes_composite_primary_key(
        conn: sqlite3.Connection,
    ) -> None:
        """Migrate the legacy global note id to a Meeting-local primary key."""

        table_info = conn.execute("PRAGMA table_info(meeting_notes)").fetchall()
        primary_key_columns = [
            str(row["name"])
            for row in sorted(
                (row for row in table_info if int(row["pk"] or 0) > 0),
                key=lambda row: int(row["pk"]),
            )
        ]
        if primary_key_columns == ["meeting_id", "id"]:
            return

        schema_objects = [
            str(row["sql"])
            for row in conn.execute(
                """SELECT sql FROM sqlite_master
                   WHERE tbl_name='meeting_notes'
                     AND type IN ('index','trigger')
                     AND sql IS NOT NULL
                   ORDER BY type,name"""
            ).fetchall()
        ]
        foreign_keys_enabled = bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE IF EXISTS meeting_notes_composite_migration")
            conn.execute(
                """CREATE TABLE meeting_notes_composite_migration (
                    id TEXT NOT NULL,
                    meeting_id TEXT NOT NULL
                        REFERENCES meetings(id) ON DELETE CASCADE,
                    body TEXT NOT NULL,
                    at_ms INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(meeting_id, id)
                )"""
            )
            conn.execute(
                """INSERT INTO meeting_notes_composite_migration(
                       id,meeting_id,body,at_ms,created_at,updated_at
                   )
                   SELECT id,meeting_id,body,at_ms,created_at,updated_at
                   FROM meeting_notes"""
            )
            conn.execute("DROP TABLE meeting_notes")
            conn.execute(
                """ALTER TABLE meeting_notes_composite_migration
                   RENAME TO meeting_notes"""
            )
            for statement in schema_objects:
                conn.execute(statement)
            violations = conn.execute("PRAGMA foreign_key_check(meeting_notes)").fetchall()
            if violations:
                raise sqlite3.IntegrityError("Meeting note migration produced foreign-key violations.")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if foreign_keys_enabled:
                conn.execute("PRAGMA foreign_keys=ON")

    def initialize(self, *, speaker_library_enabled: bool = True) -> None:
        with db._get_connection() as conn:  # shared WAL connection lifecycle
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meetings (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    state TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT 'auto',
                    transcription_mode TEXT NOT NULL DEFAULT 'live_final'
                        CHECK(transcription_mode IN ('live_final','final_only')),
                    live_provider TEXT NOT NULL,
                    final_provider TEXT NOT NULL,
                    analysis_model TEXT NOT NULL DEFAULT '',
                    aec_enabled INTEGER NOT NULL DEFAULT 1,
                    voice_library_enabled INTEGER NOT NULL DEFAULT 0,
                    consent_confirmed INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT 'captured'
                        CHECK(origin IN ('captured','imported')),
                    started_at TEXT,
                    ended_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_code TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    capture_metadata_json TEXT NOT NULL DEFAULT '{}'
                    ,audio_retention_days INTEGER NOT NULL DEFAULT 0
                    ,smart_turn_enabled INTEGER NOT NULL DEFAULT 1
                    ,auto_analyze INTEGER NOT NULL DEFAULT 1
                    ,transcript_edit_version INTEGER NOT NULL DEFAULT 0
                    ,processing_phase TEXT NOT NULL DEFAULT ''
                    ,processing_progress REAL
                    ,processing_status TEXT NOT NULL DEFAULT ''
                    ,processing_progress_updated_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_meetings_created_at
                    ON meetings(created_at DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_meetings_one_open
                    ON meetings((1))
                    WHERE state IN ('starting','recording','paused','stopping','finalizing','analyzing');

                CREATE TABLE IF NOT EXISTS meeting_audio_assets (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    codec TEXT NOT NULL DEFAULT '',
                    sample_rate INTEGER,
                    channels INTEGER,
                    duration_ms INTEGER,
                    byte_size INTEGER,
                    sha256 TEXT NOT NULL DEFAULT '',
                    track_manifest_version INTEGER NOT NULL DEFAULT 0,
                    track_manifest_json TEXT NOT NULL DEFAULT '[]',
                    equality_verified INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    UNIQUE(meeting_id, kind, relative_path)
                );
                CREATE TABLE IF NOT EXISTS meeting_audio_chunks (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    source TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    relative_path TEXT NOT NULL,
                    started_at_ms INTEGER NOT NULL,
                    ended_at_ms INTEGER NOT NULL,
                    state TEXT NOT NULL DEFAULT 'complete',
                    sha256 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(meeting_id, source, sequence)
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_audio_chunks_frontier
                    ON meeting_audio_chunks(meeting_id, state, source, ended_at_ms DESC);
                CREATE INDEX IF NOT EXISTS idx_meeting_audio_chunks_sequence
                    ON meeting_audio_chunks(meeting_id, sequence, state, source);
                CREATE TABLE IF NOT EXISTS meeting_audio_gaps (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    source TEXT NOT NULL,
                    started_at_ms INTEGER NOT NULL,
                    ended_at_ms INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_audio_gaps_timeline
                    ON meeting_audio_gaps(meeting_id, started_at_ms);
                CREATE TABLE IF NOT EXISTS meeting_transcript_checkpoints (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL,
                    cutoff_ms INTEGER NOT NULL,
                    segment_count INTEGER NOT NULL DEFAULT 0,
                    sources_json TEXT NOT NULL DEFAULT '[]',
                    frontiers_json TEXT NOT NULL DEFAULT '{}',
                    commit_ordinal INTEGER NOT NULL DEFAULT 0,
                    snapshot_kind TEXT NOT NULL DEFAULT '',
                    snapshot_json TEXT NOT NULL DEFAULT '[]',
                    snapshot_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(meeting_id, sequence)
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_transcript_checkpoints_timeline
                    ON meeting_transcript_checkpoints(meeting_id, cutoff_ms);
                CREATE TABLE IF NOT EXISTS meeting_segments (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    revision TEXT NOT NULL CHECK(revision IN ('live','canonical')),
                    source TEXT NOT NULL CHECK(source IN ('microphone','system','mixed')),
                    provider_segment_id TEXT NOT NULL DEFAULT '',
                    speaker_id TEXT,
                    speaker_label TEXT NOT NULL DEFAULT '',
                    start_ms INTEGER NOT NULL,
                    end_ms INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    confidence REAL,
                    alignment_quality TEXT NOT NULL DEFAULT 'estimated'
                        CHECK(alignment_quality IN ('exact_word','provider_segment','estimated')),
                    is_final INTEGER NOT NULL DEFAULT 1,
                    sequence INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    edit_version INTEGER NOT NULL DEFAULT 0,
                    edited_at TEXT,
                    UNIQUE(meeting_id, revision, source, sequence)
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_segments_timeline
                    ON meeting_segments(meeting_id, revision, start_ms, sequence);
                CREATE INDEX IF NOT EXISTS idx_meeting_segments_unlabeled_canonical_system
                    ON meeting_segments(meeting_id)
                    WHERE revision='canonical' AND source='system'
                      AND trim(speaker_label)=''
                      AND (speaker_id IS NULL OR trim(speaker_id)='');
                CREATE TABLE IF NOT EXISTS meeting_segment_edits (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    segment_id TEXT NOT NULL REFERENCES meeting_segments(id) ON DELETE CASCADE,
                    edit_version INTEGER NOT NULL,
                    operation TEXT NOT NULL DEFAULT 'edit'
                        CHECK(operation IN ('edit','undo')),
                    previous_text TEXT NOT NULL,
                    text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(meeting_id, edit_version)
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_segment_edits_history
                    ON meeting_segment_edits(meeting_id,segment_id,edit_version DESC);
                -- Without these two, SQLite reads both tables of all meetings
                -- for every single segment that is replaced or deleted.
                CREATE INDEX IF NOT EXISTS idx_meeting_segment_edits_segment
                    ON meeting_segment_edits(segment_id);
                CREATE TABLE IF NOT EXISTS meeting_speakers (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    label TEXT NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    display_name_source TEXT NOT NULL DEFAULT 'anonymous'
                        CHECK(display_name_source IN ('anonymous','profile','manual')),
                    source_hint TEXT NOT NULL DEFAULT '',
                    profile_id TEXT,
                    confidence REAL,
                    participant_name TEXT NOT NULL DEFAULT '',
                    participant_address TEXT NOT NULL DEFAULT '',
                    participant_link_source TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_speakers_meeting
                    ON meeting_speakers(meeting_id, created_at, id);
                CREATE TABLE IF NOT EXISTS speaker_profiles (
                    id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    embedding_json TEXT NOT NULL DEFAULT '[]',
                    embedding_blob BLOB,
                    enrollment_embedding_blob BLOB,
                    enrollment_sample_count INTEGER NOT NULL DEFAULT 0,
                    enrollment_weight_sum REAL NOT NULL DEFAULT 0.0,
                    enrollment_resultant_norm REAL NOT NULL DEFAULT 0.0,
                    enrolled_at TEXT,
                    is_named INTEGER NOT NULL DEFAULT 0,
                    sample_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS speaker_profile_observations (
                    id TEXT PRIMARY KEY,
                    profile_id TEXT NOT NULL REFERENCES speaker_profiles(id) ON DELETE CASCADE,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    segment_id TEXT REFERENCES meeting_segments(id) ON DELETE SET NULL,
                    similarity REAL,
                    embedding_blob BLOB,
                    quality REAL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_speaker_profile_observations_lookup
                    ON speaker_profile_observations(meeting_id, profile_id, similarity, segment_id);
                CREATE INDEX IF NOT EXISTS idx_speaker_profile_observations_profile
                    ON speaker_profile_observations(profile_id);
                CREATE INDEX IF NOT EXISTS idx_speaker_profile_observations_segment
                    ON speaker_profile_observations(segment_id);
                CREATE TABLE IF NOT EXISTS speaker_profile_previews (
                    profile_id TEXT PRIMARY KEY REFERENCES speaker_profiles(id) ON DELETE CASCADE,
                    audio_blob BLOB NOT NULL,
                    mime_type TEXT NOT NULL DEFAULT 'audio/wav'
                        CHECK(mime_type='audio/wav'),
                    duration_ms INTEGER NOT NULL
                        CHECK(duration_ms BETWEEN 2000 AND 4000),
                    source TEXT NOT NULL
                        CHECK(source IN ('enrollment','microphone','system')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS speaker_library_state (
                    id INTEGER PRIMARY KEY CHECK(id=1),
                    enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meeting_outputs (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    error_message TEXT NOT NULL DEFAULT '',
                    version INTEGER NOT NULL DEFAULT 1,
                    supersedes_id TEXT,
                    transcript_revision TEXT NOT NULL DEFAULT 'canonical',
                    transcript_edit_version INTEGER NOT NULL DEFAULT 0,
                    provider TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(meeting_id, kind, schema_version)
                );
                CREATE TABLE IF NOT EXISTS meeting_output_versions (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    schema_version TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    supersedes_id TEXT,
                    transcript_revision TEXT NOT NULL DEFAULT 'canonical',
                    transcript_edit_version INTEGER NOT NULL DEFAULT 0,
                    provider TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(meeting_id,kind,schema_version,version)
                );
                CREATE TABLE IF NOT EXISTS meeting_analysis_chunks (
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    stage TEXT NOT NULL CHECK(stage IN ('single','map','reduce')),
                    input_sha256 TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    schema_version TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(meeting_id,stage,input_sha256,model,schema_version)
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_analysis_chunks_recent
                    ON meeting_analysis_chunks(meeting_id,updated_at DESC);
                CREATE TABLE IF NOT EXISTS meeting_notes (
                    id TEXT NOT NULL,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    body TEXT NOT NULL,
                    at_ms INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(meeting_id, id)
                );
                CREATE TABLE IF NOT EXISTS meeting_note_write_heads (
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    note_id TEXT NOT NULL,
                    writer_id TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(meeting_id, note_id)
                );
                CREATE TABLE IF NOT EXISTS meeting_action_items (
                    id TEXT NOT NULL,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    text TEXT NOT NULL,
                    owner TEXT,
                    owner_speaker_id TEXT,
                    due_date TEXT,
                    status TEXT NOT NULL CHECK(status IN ('open','done','dismissed')) DEFAULT 'open',
                    segment_ids_json TEXT NOT NULL DEFAULT '[]',
                    user_modified INTEGER NOT NULL DEFAULT 0,
                    provenance TEXT NOT NULL DEFAULT 'automatic'
                        CHECK(provenance IN ('automatic','user_modified','carried_user')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(meeting_id, id)
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_action_items_status
                    ON meeting_action_items(meeting_id, status, created_at);
                CREATE TABLE IF NOT EXISTS meeting_chat_threads (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    title TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meeting_chat_messages (
                    id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES meeting_chat_threads(id) ON DELETE CASCADE,
                    role TEXT NOT NULL CHECK(role IN ('user','assistant','system')),
                    content TEXT NOT NULL,
                    citations_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_chat_threads_updated
                    ON meeting_chat_threads(meeting_id,updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_meeting_chat_messages_order
                    ON meeting_chat_messages(thread_id,created_at,id);
                CREATE TABLE IF NOT EXISTS meeting_deliveries (
                    id TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    request_json TEXT NOT NULL DEFAULT '{}',
                    response_json TEXT NOT NULL DEFAULT '{}',
                    error_message TEXT NOT NULL DEFAULT '',
                    payload_version INTEGER NOT NULL DEFAULT 1,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    next_attempt_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_deliveries_meeting
                    ON meeting_deliveries(meeting_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS meeting_delivery_confirmations (
                    confirmation_token TEXT PRIMARY KEY,
                    meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL,
                    delivery_id TEXT UNIQUE REFERENCES meeting_deliveries(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    consumed_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_meeting_delivery_confirmations_meeting
                    ON meeting_delivery_confirmations(meeting_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS meeting_store_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS meeting_segments_fts USING fts5(
                    meeting_id, segment_id UNINDEXED, revision,
                    text, speaker_label, tokenize='unicode61'
                );
                CREATE TRIGGER IF NOT EXISTS meeting_segments_fts_insert AFTER INSERT ON meeting_segments BEGIN
                    INSERT INTO meeting_segments_fts(rowid,meeting_id,segment_id,revision,text,speaker_label)
                    VALUES (new.rowid,new.meeting_id,new.id,new.revision,new.text,new.speaker_label);
                END;
                CREATE TRIGGER IF NOT EXISTS meeting_segments_fts_update
                AFTER UPDATE OF id,meeting_id,revision,text,speaker_label ON meeting_segments BEGIN
                    DELETE FROM meeting_segments_fts WHERE rowid=old.rowid;
                    INSERT INTO meeting_segments_fts(rowid,meeting_id,segment_id,revision,text,speaker_label)
                    VALUES (new.rowid,new.meeting_id,new.id,new.revision,new.text,new.speaker_label);
                END;
                CREATE TRIGGER IF NOT EXISTS meeting_segments_fts_delete AFTER DELETE ON meeting_segments BEGIN
                    DELETE FROM meeting_segments_fts WHERE rowid=old.rowid;
                END;
                """
            )
            self._ensure_meeting_notes_composite_primary_key(conn)
            profile_columns = {row["name"] for row in conn.execute("PRAGMA table_info(speaker_profiles)")}
            if "embedding_blob" not in profile_columns:
                conn.execute("ALTER TABLE speaker_profiles ADD COLUMN embedding_blob BLOB")
            if "is_named" not in profile_columns:
                conn.execute("ALTER TABLE speaker_profiles ADD COLUMN is_named INTEGER NOT NULL DEFAULT 0")
            if "enrollment_embedding_blob" not in profile_columns:
                conn.execute("ALTER TABLE speaker_profiles ADD COLUMN enrollment_embedding_blob BLOB")
            if "enrollment_sample_count" not in profile_columns:
                conn.execute(
                    "ALTER TABLE speaker_profiles ADD COLUMN enrollment_sample_count INTEGER NOT NULL DEFAULT 0"
                )
            if "enrollment_weight_sum" not in profile_columns:
                conn.execute("ALTER TABLE speaker_profiles ADD COLUMN enrollment_weight_sum REAL NOT NULL DEFAULT 0.0")
            if "enrollment_resultant_norm" not in profile_columns:
                conn.execute(
                    "ALTER TABLE speaker_profiles ADD COLUMN enrollment_resultant_norm REAL NOT NULL DEFAULT 0.0"
                )
            if "enrolled_at" not in profile_columns:
                conn.execute("ALTER TABLE speaker_profiles ADD COLUMN enrolled_at TEXT")
            observation_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(speaker_profile_observations)")
            }
            if "embedding_blob" not in observation_columns:
                conn.execute("ALTER TABLE speaker_profile_observations ADD COLUMN embedding_blob BLOB")
            if "quality" not in observation_columns:
                conn.execute("ALTER TABLE speaker_profile_observations ADD COLUMN quality REAL")
            meeting_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meetings)")}
            if "transcription_mode" not in meeting_columns:
                conn.execute(
                    """ALTER TABLE meetings ADD COLUMN transcription_mode TEXT NOT NULL DEFAULT 'live_final'
                       CHECK(transcription_mode IN ('live_final','final_only'))"""
                )
            if "audio_retention_days" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN audio_retention_days INTEGER NOT NULL DEFAULT 0")
            if "smart_turn_enabled" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN smart_turn_enabled INTEGER NOT NULL DEFAULT 1")
            if "auto_analyze" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN auto_analyze INTEGER NOT NULL DEFAULT 1")
            if "origin" not in meeting_columns:
                conn.execute(
                    """ALTER TABLE meetings ADD COLUMN origin TEXT NOT NULL DEFAULT 'captured'
                       CHECK(origin IN ('captured','imported'))"""
                )
            if "transcript_edit_version" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN transcript_edit_version INTEGER NOT NULL DEFAULT 0")
            if "processing_phase" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN processing_phase TEXT NOT NULL DEFAULT ''")
            if "processing_progress" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN processing_progress REAL")
            if "processing_status" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN processing_status TEXT NOT NULL DEFAULT ''")
            if "processing_progress_updated_at" not in meeting_columns:
                conn.execute("ALTER TABLE meetings ADD COLUMN processing_progress_updated_at TEXT")
            # This is the model for future analysis, chat, and speaker suggestions.
            # Keep historical output provenance and cached chunk model IDs intact.
            conn.executemany(
                "UPDATE meetings SET analysis_model=? WHERE lower(trim(analysis_model))=?",
                (
                    ("muse-spark-1.3", "muse-spark-1.2"),
                    ("muse-spark-1.3", "muse-spark-1.2-contributor"),
                    ("muse-spark-1.3", "muse-spark-1.3-contributor"),
                ),
            )
            asset_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_audio_assets)")}
            if "track_manifest_version" not in asset_columns:
                conn.execute(
                    """ALTER TABLE meeting_audio_assets ADD COLUMN track_manifest_version
                       INTEGER NOT NULL DEFAULT 0"""
                )
            if "track_manifest_json" not in asset_columns:
                conn.execute(
                    """ALTER TABLE meeting_audio_assets ADD COLUMN track_manifest_json
                       TEXT NOT NULL DEFAULT '[]'"""
                )
            if "equality_verified" not in asset_columns:
                conn.execute(
                    """ALTER TABLE meeting_audio_assets ADD COLUMN equality_verified
                       INTEGER NOT NULL DEFAULT 0"""
                )
            segment_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_segments)")}
            if "alignment_quality" not in segment_columns:
                # Existing rows predate timing provenance.  Treating them as
                # estimated is deliberately conservative: their timestamps may
                # be real, but the database has no evidence of how they were
                # produced.
                conn.execute(
                    """ALTER TABLE meeting_segments ADD COLUMN alignment_quality TEXT NOT NULL
                       DEFAULT 'estimated'
                       CHECK(alignment_quality IN ('exact_word','provider_segment','estimated'))"""
                )
            if "edit_version" not in segment_columns:
                conn.execute("ALTER TABLE meeting_segments ADD COLUMN edit_version INTEGER NOT NULL DEFAULT 0")
            if "edited_at" not in segment_columns:
                conn.execute("ALTER TABLE meeting_segments ADD COLUMN edited_at TEXT")
            speaker_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_speakers)")}
            if "display_name_source" not in speaker_columns:
                conn.execute(
                    """ALTER TABLE meeting_speakers ADD COLUMN display_name_source TEXT
                       NOT NULL DEFAULT 'anonymous'
                       CHECK(display_name_source IN ('anonymous','profile','manual'))"""
                )
                conn.execute(
                    """UPDATE meeting_speakers SET display_name_source='profile'
                       WHERE profile_id IS NOT NULL AND display_name<>label"""
                )
            for name in (
                "participant_name",
                "participant_address",
                "participant_link_source",
            ):
                if name not in speaker_columns:
                    conn.execute(f"ALTER TABLE meeting_speakers ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            # A previous Meeting rename flow could accidentally promote the
            # generated placeholder (for example ``Speaker a1b2c3``) to a
            # user-named biometric profile. Repair only the exact generated
            # label and only profiles without an explicit enrollment sample.
            # Real user-chosen names and enrolled profiles are left untouched.
            generated_profile_ids = [
                str(row["id"])
                for row in conn.execute(
                    """SELECT id FROM speaker_profiles
                       WHERE is_named=1 AND enrollment_sample_count=0
                         AND lower(trim(display_name))=
                             lower('Speaker ' || substr(id,1,6))"""
                ).fetchall()
            ]
            for generated_profile_id in generated_profile_ids:
                conn.execute(
                    """UPDATE meeting_segments SET speaker_label=(
                         SELECT label FROM meeting_speakers s
                         WHERE s.id=meeting_segments.speaker_id
                       ) WHERE speaker_id IN (
                         SELECT id FROM meeting_speakers
                         WHERE profile_id=? AND display_name_source='profile'
                       )""",
                    (generated_profile_id,),
                )
                conn.execute(
                    """UPDATE meeting_speakers
                       SET display_name=label,display_name_source='anonymous'
                       WHERE profile_id=? AND display_name_source='profile'""",
                    (generated_profile_id,),
                )
                conn.execute(
                    "UPDATE speaker_profiles SET is_named=0 WHERE id=?",
                    (generated_profile_id,),
                )
            checkpoint_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(meeting_transcript_checkpoints)")
            }
            if "frontiers_json" not in checkpoint_columns:
                conn.execute(
                    """ALTER TABLE meeting_transcript_checkpoints
                       ADD COLUMN frontiers_json TEXT NOT NULL DEFAULT '{}'"""
                )
            if "commit_ordinal" not in checkpoint_columns:
                conn.execute(
                    """ALTER TABLE meeting_transcript_checkpoints
                       ADD COLUMN commit_ordinal INTEGER NOT NULL DEFAULT 0"""
                )
            if "snapshot_kind" not in checkpoint_columns:
                conn.execute(
                    """ALTER TABLE meeting_transcript_checkpoints
                       ADD COLUMN snapshot_kind TEXT NOT NULL DEFAULT ''"""
                )
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_meeting_checkpoint_commit_ordinal
                   ON meeting_transcript_checkpoints(meeting_id,commit_ordinal)
                   WHERE commit_ordinal > 0"""
            )
            # Older rows remain unclassified and are checked from their original bytes.
            conn.execute(
                """CREATE INDEX IF NOT EXISTS idx_meeting_checkpoint_active
                   ON meeting_transcript_checkpoints(meeting_id,commit_ordinal DESC,updated_at DESC,snapshot_kind)
                   WHERE snapshot_kind <> 'pruned'"""
            )
            output_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_outputs)")}
            if "version" not in output_columns:
                conn.execute("ALTER TABLE meeting_outputs ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
            if "supersedes_id" not in output_columns:
                conn.execute("ALTER TABLE meeting_outputs ADD COLUMN supersedes_id TEXT")
            if "transcript_revision" not in output_columns:
                conn.execute(
                    "ALTER TABLE meeting_outputs ADD COLUMN transcript_revision TEXT NOT NULL DEFAULT 'canonical'"
                )
            if "provider" not in output_columns:
                conn.execute("ALTER TABLE meeting_outputs ADD COLUMN provider TEXT NOT NULL DEFAULT ''")
            if "transcript_edit_version" not in output_columns:
                conn.execute(
                    "ALTER TABLE meeting_outputs ADD COLUMN transcript_edit_version INTEGER NOT NULL DEFAULT 0"
                )
            output_version_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_output_versions)")}
            if "transcript_edit_version" not in output_version_columns:
                conn.execute(
                    "ALTER TABLE meeting_output_versions ADD COLUMN transcript_edit_version INTEGER NOT NULL DEFAULT 0"
                )
            action_item_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_action_items)")}
            if "owner_speaker_id" not in action_item_columns:
                conn.execute("ALTER TABLE meeting_action_items ADD COLUMN owner_speaker_id TEXT")
                speaker_names: dict[tuple[str, str], set[str]] = {}
                for speaker in conn.execute("SELECT meeting_id,id,label,display_name FROM meeting_speakers").fetchall():
                    for candidate in (speaker["label"], speaker["display_name"]):
                        key = _action_semantic_key(candidate)
                        if key:
                            speaker_names.setdefault((str(speaker["meeting_id"]), key), set()).add(str(speaker["id"]))
                for action in conn.execute(
                    "SELECT meeting_id,id,owner FROM meeting_action_items WHERE owner IS NOT NULL"
                ).fetchall():
                    matches = speaker_names.get(
                        (str(action["meeting_id"]), _action_semantic_key(action["owner"])), set()
                    )
                    if len(matches) == 1:
                        conn.execute(
                            "UPDATE meeting_action_items SET owner_speaker_id=? WHERE meeting_id=? AND id=?",
                            (next(iter(matches)), action["meeting_id"], action["id"]),
                        )
            if "provenance" not in action_item_columns:
                conn.execute(
                    """ALTER TABLE meeting_action_items ADD COLUMN provenance TEXT NOT NULL
                       DEFAULT 'automatic'
                       CHECK(provenance IN ('automatic','user_modified','carried_user'))"""
                )
                conn.execute(
                    """UPDATE meeting_action_items SET provenance='user_modified'
                       WHERE user_modified=1"""
                )
            delivery_columns = {row["name"] for row in conn.execute("PRAGMA table_info(meeting_deliveries)")}
            if "payload_version" not in delivery_columns:
                conn.execute("ALTER TABLE meeting_deliveries ADD COLUMN payload_version INTEGER NOT NULL DEFAULT 1")
            if "attempt_count" not in delivery_columns:
                conn.execute("ALTER TABLE meeting_deliveries ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0")
            if "idempotency_key" not in delivery_columns:
                conn.execute("ALTER TABLE meeting_deliveries ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''")
            if "next_attempt_at" not in delivery_columns:
                conn.execute("ALTER TABLE meeting_deliveries ADD COLUMN next_attempt_at TEXT NOT NULL DEFAULT ''")
            self._backfill_canonical_system_speaker(conn)
            conn.execute("SAVEPOINT migrate_meeting_segments_fts")
            try:
                self._ensure_meeting_segments_fts(conn)
            except Exception:
                conn.execute("ROLLBACK TO migrate_meeting_segments_fts")
                conn.execute("RELEASE migrate_meeting_segments_fts")
                raise
            else:
                conn.execute("RELEASE migrate_meeting_segments_fts")
            conn.execute("SAVEPOINT migrate_meeting_outputs_fts")
            try:
                self._ensure_meeting_outputs_fts(conn)
            except Exception:
                conn.execute("ROLLBACK TO migrate_meeting_outputs_fts")
                conn.execute("RELEASE migrate_meeting_outputs_fts")
                raise
            else:
                conn.execute("RELEASE migrate_meeting_outputs_fts")
            conn.execute(
                """INSERT OR IGNORE INTO speaker_library_state(id,enabled,updated_at)
                   VALUES (1,?,?)""",
                (1 if speaker_library_enabled else 0, _utc_now()),
            )
            conn.commit()

    def recover_interrupted(self) -> int:
        """Recover each unfinished workflow at the phase where it stopped."""
        now = _utc_now()
        with db._get_connection() as conn:
            open_meeting_ids = [
                str(row["id"])
                for row in conn.execute(
                    "SELECT id FROM meetings WHERE state IN ('starting','recording','paused','stopping','finalizing','analyzing')"
                ).fetchall()
            ]
            for meeting_id in open_meeting_ids:
                self._restore_latest_transcript_checkpoint_conn(conn, meeting_id, now)
            analysis_cursor = conn.execute(
                """
                UPDATE meetings
                SET state = 'analysis_failed', updated_at = ?,
                    error_code = 'process_interrupted_during_analysis',
                    error_message = 'The canonical transcript is intact; Scriber stopped during meeting analysis.',
                    processing_phase = '', processing_progress = NULL,
                    processing_status = '', processing_progress_updated_at = NULL
                WHERE state = 'analyzing'
                """,
                (now,),
            )
            finalization_cursor = conn.execute(
                """
                UPDATE meetings
                SET state = 'finalization_failed', ended_at = COALESCE(ended_at, ?),
                    updated_at = ?,
                    error_code = 'process_interrupted_during_finalization',
                    error_message = 'The saved audio is intact; Scriber stopped while creating the final transcript.',
                    processing_phase = '', processing_progress = NULL,
                    processing_status = '', processing_progress_updated_at = NULL
                WHERE state IN ('stopping','finalizing')
                """,
                (now, now),
            )
            interrupted_cursor = conn.execute(
                """
                UPDATE meetings
                SET state = 'interrupted', ended_at = COALESCE(ended_at, ?), updated_at = ?, error_code = 'process_interrupted',
                    error_message = 'Scriber stopped before the meeting workflow completed.',
                    processing_phase = '', processing_progress = NULL,
                    processing_status = '', processing_progress_updated_at = NULL
                WHERE state IN ('starting','recording','paused')
                """,
                (now, now),
            )
            conn.execute(
                """
                UPDATE meeting_deliveries
                SET status = 'outcome_unknown', updated_at = ?,
                    error_message = 'process_interrupted_during_delivery'
                WHERE status = 'sending'
                """,
                (now,),
            )
            conn.commit()
            return int(analysis_cursor.rowcount) + int(finalization_cursor.rowcount) + int(interrupted_cursor.rowcount)

    @staticmethod
    def _restore_latest_transcript_checkpoint_conn(conn: sqlite3.Connection, meeting_id: str, now: str) -> int:
        """Restore missing live segments from the newest checksum-valid snapshot.

        Checkpoints never overwrite rows that survived the interruption. This
        preserves provider updates received after the checkpoint while still
        filling gaps caused by a process crash or an incomplete final write.
        """
        checkpoints = conn.execute(
            """SELECT sequence,snapshot_json,snapshot_sha256,segment_count,
                      frontiers_json,commit_ordinal
               FROM meeting_transcript_checkpoints WHERE meeting_id=?
               ORDER BY commit_ordinal DESC,updated_at DESC,sequence DESC""",
            (meeting_id,),
        ).fetchall()
        by_sequence = {int(row["sequence"]): row for row in checkpoints}

        def validated_payload(
            checkpoint: sqlite3.Row,
        ) -> (
            tuple[
                str,
                list[dict[str, Any]],
                int | None,
                list[dict[str, Any]],
                int | None,
            ]
            | None
        ):
            raw_snapshot = str(checkpoint["snapshot_json"])
            if hashlib.sha256(raw_snapshot.encode("utf-8")).hexdigest() != checkpoint["snapshot_sha256"]:
                return None
            parsed = _loads(raw_snapshot, None)
            if isinstance(parsed, dict):
                parsed_frontiers = parsed.get("frontiers")
                parsed_segments = parsed.get("segments")
                schema_version = parsed.get("schemaVersion")
                if not isinstance(parsed_frontiers, dict) or not isinstance(parsed_segments, list):
                    return None
                if _json(parsed_frontiers) != str(checkpoint["frontiers_json"]):
                    return None
                raw_logical = parsed_frontiers.get("logical")
                if not isinstance(raw_logical, dict):
                    return None
                try:
                    logical = {str(key): max(0, int(value)) for key, value in raw_logical.items()}
                    scalar_frontier = min(logical.values()) if logical else 0
                except TypeError, ValueError:
                    return None
                valid_segments = True
                for item in parsed_segments:
                    if not isinstance(item, dict):
                        valid_segments = False
                        break
                    source = str(item.get("source", ""))
                    try:
                        end_ms = int(item.get("endMs", 0))
                    except TypeError, ValueError:
                        valid_segments = False
                        break
                    frontier = logical.get(source, 0) if source in {"microphone", "system"} else scalar_frontier
                    if end_ms > frontier:
                        valid_segments = False
                        break
                if not valid_segments:
                    return None
                if schema_version == 2:
                    if len(parsed_segments) != int(checkpoint["segment_count"]):
                        return None
                    return "full", parsed_segments, None, [], None
                if schema_version != TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION:
                    return None
                kind = str(parsed.get("kind") or "")
                if kind not in {"full", "delta"}:
                    return None
                base_sequence = parsed.get("baseSequence")
                if kind == "full":
                    if base_sequence is not None or len(parsed_segments) != int(checkpoint["segment_count"]):
                        return None
                    return kind, parsed_segments, None, [], None
                if isinstance(base_sequence, bool) or not isinstance(base_sequence, int):
                    return None
                try:
                    total_segment_count = int(parsed.get("totalSegmentCount", -1))
                except TypeError, ValueError:
                    return None
                if total_segment_count != int(checkpoint["segment_count"]):
                    return None
                fallback_segments = parsed.get("fallbackSegments", [])
                fallback_base_sequence = parsed.get("fallbackBaseSequence")
                if fallback_base_sequence is None:
                    fallback_segments = []
                elif (
                    isinstance(fallback_base_sequence, bool)
                    or not isinstance(fallback_base_sequence, int)
                    or not isinstance(fallback_segments, list)
                    or not all(isinstance(item, dict) for item in fallback_segments)
                ):
                    return None
                for item in fallback_segments:
                    source = str(item.get("source", ""))
                    try:
                        end_ms = int(item.get("endMs", 0))
                    except TypeError, ValueError:
                        return None
                    frontier = logical.get(source, 0) if source in {"microphone", "system"} else scalar_frontier
                    if end_ms > frontier:
                        return None
                return (
                    kind,
                    parsed_segments,
                    base_sequence,
                    fallback_segments,
                    fallback_base_sequence,
                )
            if not isinstance(parsed, list) or len(parsed) != int(checkpoint["segment_count"]):
                return None
            if all(isinstance(item, dict) for item in parsed):
                return "full", parsed, None, [], None
            return None

        snapshot: list[dict[str, Any]] | None = None
        for checkpoint in checkpoints:
            validated = validated_payload(checkpoint)
            if validated is None:
                continue
            kind, items, base_sequence, fallback_items, fallback_base_sequence = validated
            if kind == "full":
                snapshot = items
                break
            recovery_paths = (
                (base_sequence, items),
                (fallback_base_sequence, fallback_items),
            )
            for candidate_base_sequence, candidate_items in recovery_paths:
                base = by_sequence.get(int(candidate_base_sequence)) if candidate_base_sequence is not None else None
                if base is None:
                    continue
                validated_base = validated_payload(base)
                if validated_base is None or validated_base[0] != "full":
                    continue
                merged = {str(item.get("id") or ""): item for item in validated_base[1]}
                if "" in merged:
                    continue
                for item in candidate_items:
                    segment_id = str(item.get("id") or "")
                    if not segment_id:
                        merged = {}
                        break
                    merged[segment_id] = item
                if len(merged) != int(checkpoint["segment_count"]):
                    continue
                snapshot = sorted(
                    merged.values(),
                    key=lambda item: (
                        max(0, int(item.get("startMs", 0))),
                        int(item.get("sequence", 0)),
                        str(item.get("id", "")),
                    ),
                )
                break
            if snapshot is not None:
                break
        if snapshot is None:
            return 0

        restored = 0
        for item in snapshot:
            source = str(item.get("source", ""))
            segment_id = str(item.get("id", ""))
            text = str(item.get("text", ""))
            if source not in {"microphone", "system", "mixed"} or not segment_id or not text:
                continue
            cursor = conn.execute(
                """INSERT OR IGNORE INTO meeting_segments (
                   id,meeting_id,revision,source,provider_segment_id,speaker_id,speaker_label,
                   start_ms,end_ms,text,confidence,alignment_quality,is_final,sequence,created_at
                   ) VALUES (?,?, 'live',?, '',?,?,?,?,?,?,?,1,?,?)""",
                (
                    segment_id,
                    meeting_id,
                    source,
                    item.get("speakerId"),
                    str(item.get("speakerLabel", "")),
                    max(0, int(item.get("startMs", 0))),
                    max(0, int(item.get("endMs", 0))),
                    text,
                    item.get("confidence"),
                    (
                        str(item.get("alignmentQuality", "estimated"))
                        if str(item.get("alignmentQuality", "estimated")) in ALIGNMENT_QUALITIES
                        else "estimated"
                    ),
                    int(item.get("sequence", 0)),
                    now,
                ),
            )
            restored += int(cursor.rowcount)
        return restored
