"""Persistent meeting workspace data model.

The meeting store deliberately keeps live transcription revisions separate from
the canonical post-meeting transcript. Audio capture and provider orchestration
sit above this module; all mutations here are short SQLite transactions so an
interrupted desktop process can recover the last durable state.
"""

from __future__ import annotations

import builtins
import hashlib
import hmac
import io
import json
import math
import re
import shutil
import sqlite3
import struct
import wave
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from uuid import uuid4

from src import database as db

OPEN_STATES = frozenset({"starting", "recording", "paused", "stopping", "finalizing", "analyzing"})
TERMINAL_STATES = frozenset(
    {"ready", "capture_failed", "finalization_failed", "analysis_failed", "interrupted", "discarded"}
)
MEETING_STATES = OPEN_STATES | TERMINAL_STATES
ALIGNMENT_QUALITIES = frozenset({"exact_word", "provider_segment", "estimated"})
AUDIO_ASSET_TRACK_MANIFEST_VERSION = 2
AUDIO_ASSET_TRACK_SOURCES = frozenset({"microphone", "mic_clean", "system", "mixed"})
TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION = 3
MEETING_SEGMENTS_FTS_SCHEMA_VERSION = 2
MEETING_SEGMENTS_FTS_SCHEMA_KEY = "meeting_segments_fts_schema_version"
# Version 1 keys output FTS rows on the base-table rowid. Version 0 (legacy)
# matched the UNINDEXED output_id column, which made each repair quadratic.
MEETING_OUTPUTS_FTS_SCHEMA_VERSION = 1
MEETING_OUTPUTS_FTS_SCHEMA_KEY = "meeting_outputs_fts_schema_version"
VOICE_PROFILE_MATCH_THRESHOLD = 0.82
VOICE_PROFILE_MATCH_MARGIN = 0.08
VOICE_PROFILE_PREVIEW_MAX_BYTES = 384 * 1024
VOICE_PROFILE_PREVIEW_SOURCES = frozenset({"enrollment", "microphone", "system"})
# A compact base every 10 minutes keeps work bounded. Delta checkpoints carry
# an additional previous-base tail, so one corrupt base row cannot invalidate
# the rest of a long meeting's recovery interval.
TRANSCRIPT_CHECKPOINT_BASE_INTERVAL = 20
FINAL_PROVIDER_RETRY_STATES = frozenset({"finalization_failed", "capture_failed", "interrupted"})
MEETING_PROCESSING_PHASES = frozenset({"finalize", "analysis"})
MEETING_PROCESSING_STATE_BY_PHASE = {
    "finalize": "finalizing",
    "analysis": "analyzing",
}
MEETING_AUDIO_SPEAKER_LABEL = "Meeting audio"
MAX_MEETING_NOTE_BODY_UTF8_BYTES = 48 * 1024
MAX_MEETING_NOTE_WRITE_GENERATION = (1 << 53) - 1
_MEETING_NOTE_WRITER_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,96}\Z")

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "starting": frozenset({"recording", "finalizing", "capture_failed", "interrupted", "discarded"}),
    "recording": frozenset({"paused", "stopping", "capture_failed", "interrupted", "discarded"}),
    "paused": frozenset({"recording", "stopping", "capture_failed", "interrupted", "discarded"}),
    "stopping": frozenset({"finalizing", "finalization_failed", "capture_failed", "interrupted"}),
    "finalizing": frozenset({"analyzing", "ready", "finalization_failed", "interrupted"}),
    "analyzing": frozenset({"ready", "analysis_failed", "interrupted"}),
    "finalization_failed": frozenset({"finalizing", "discarded"}),
    "analysis_failed": frozenset({"analyzing", "ready", "discarded"}),
    "capture_failed": frozenset({"finalizing", "discarded"}),
    "interrupted": frozenset({"recording", "finalizing", "discarded"}),
    "ready": frozenset({"analyzing", "discarded"}),
    "discarded": frozenset(),
}


class MeetingStoreError(RuntimeError):
    """Base class for meeting persistence errors."""


class MeetingNotFound(MeetingStoreError):
    pass


class MeetingConflict(MeetingStoreError):
    pass


class VoiceLibraryDisabled(MeetingConflict):
    pass


class InvalidMeetingTransition(MeetingStoreError):
    pass


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except TypeError, json.JSONDecodeError:
        return fallback


def _normalized_meeting_note_body(body: str) -> str:
    normalized = str(body).strip()
    if len(normalized.encode("utf-8")) > MAX_MEETING_NOTE_BODY_UTF8_BYTES:
        raise ValueError("Meeting note exceeds the 48 KiB UTF-8 size limit.")
    return normalized


def _generated_speaker_profile_name(profile_id: str) -> str:
    return f"Speaker {str(profile_id)[:6]}"


def _is_generated_speaker_profile_name(profile_id: str, display_name: str) -> bool:
    return " ".join(str(display_name).split()).casefold() == _generated_speaker_profile_name(profile_id).casefold()


def _stable_meeting_speaker_id(
    meeting_id: str,
    revision: str,
    source: str,
    speaker_label: str,
) -> str:
    """Return the existing content-stable, meeting-local speaker identity."""
    return hashlib.sha256(f"{meeting_id}\0{revision}\0{source}\0{speaker_label.casefold()}".encode()).hexdigest()[:32]


_STABLE_ACTION_ID_RE = re.compile(r"action-[0-9a-f]{20}\Z")


def _action_semantic_key(value: Any) -> str:
    return " ".join(re.findall(r"\w+", str(value or "").casefold()))


def _action_segment_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(str(item) for item in value if str(item)))


def _action_collision_id(
    preferred_id: str,
    text: str,
    segment_ids: list[str],
    *,
    salt: int = 0,
) -> str:
    """Resolve legacy/model ID collisions without dropping a new action."""
    citation_key = "\0".join(sorted(set(segment_ids)))
    digest = hashlib.sha256(
        (f"meeting-action-collision-v1\0{preferred_id}\0{_action_semantic_key(text)}\0{citation_key}\0{salt}").encode()
    ).hexdigest()[:20]
    return f"action-{digest}"


def _action_user_match_score(incoming: dict[str, Any], existing: dict[str, Any]) -> float | None:
    """Score only strong evidence that a regenerated action is the edited row."""
    incoming_id = str(incoming["id"])
    existing_id = str(existing["id"])
    if incoming_id == existing_id and _STABLE_ACTION_ID_RE.fullmatch(incoming_id):
        # Content fields can legitimately differ because the user edited them;
        # a content-addressed ID remains the authoritative generated identity.
        return 10_000.0

    incoming_key = _action_semantic_key(incoming["text"])
    existing_key = _action_semantic_key(existing["text"])
    incoming_citations = set(incoming["segmentIds"])
    existing_citations = set(existing["segmentIds"])
    overlap = incoming_citations & existing_citations
    if incoming_key and incoming_key == existing_key:
        return 9_000.0 + len(overlap)
    if not incoming_key or not existing_key or not overlap:
        return None

    incoming_tokens = set(incoming_key.split())
    existing_tokens = set(existing_key.split())
    token_union = incoming_tokens | existing_tokens
    token_similarity = len(incoming_tokens & existing_tokens) / len(token_union) if token_union else 0.0
    citation_similarity = len(overlap) / max(1, min(len(incoming_citations), len(existing_citations)))
    if token_similarity < 0.45:
        return None
    return 1_000.0 + token_similarity * 100.0 + citation_similarity * 10.0


@dataclass(frozen=True)
class MeetingCreate:
    title: str
    language: str = "auto"
    transcription_mode: str = "live_final"
    live_provider: str = "soniox"
    final_provider: str = "soniox_async"
    analysis_model: str = ""
    aec_enabled: bool = True
    voice_library_enabled: bool = False
    consent_confirmed: bool = False
    origin: str = "captured"
    audio_retention_days: int = 0
    smart_turn_enabled: bool = True
    auto_analyze: bool = True
    capture_metadata: dict[str, Any] | None = None


def valid_mix_inputs(source: str, inputs: Any) -> bool:
    if not isinstance(inputs, list) or not inputs:
        return False
    if not all(isinstance(s, str) and s in ("microphone", "mic_clean", "system") for s in inputs):
        return False
    sources = set(inputs)
    if len(sources) != len(inputs):
        return False
    if "system" in sources and len(sources) > 1:
        return source == "mixed"
    return source in sources


class MeetingStore:
    """Normalized meeting persistence backed by Scriber's shared SQLite DB."""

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
        fts_count = int(conn.execute("SELECT COUNT(*) FROM meeting_segments_fts").fetchone()[0])
        missing = conn.execute(
            """SELECT 1 FROM meeting_segments s
               LEFT JOIN meeting_segments_fts f ON f.rowid=s.rowid
               WHERE f.rowid IS NULL LIMIT 1"""
        ).fetchone()
        orphaned = conn.execute(
            """SELECT 1 FROM meeting_segments_fts f
               LEFT JOIN meeting_segments s ON s.rowid=f.rowid
               WHERE s.rowid IS NULL LIMIT 1"""
        ).fetchone()
        if segment_count != fts_count or missing is not None or orphaned is not None:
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
                    ("muse-spark-1.3-contributor", "muse-spark-1.2-contributor"),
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
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_meeting_checkpoint_commit_ordinal
                   ON meeting_transcript_checkpoints(meeting_id,commit_ordinal)
                   WHERE commit_ordinal > 0"""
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

    def create(
        self,
        request: MeetingCreate,
        *,
        meeting_id: str | None = None,
    ) -> dict[str, Any]:
        origin = str(request.origin or "captured").strip().lower()
        if origin not in {"captured", "imported"}:
            raise ValueError("Meeting origin must be captured or imported.")
        transcription_mode = str(request.transcription_mode or "live_final").strip().lower()
        if transcription_mode not in {"live_final", "final_only"}:
            raise ValueError("Meeting transcription mode must be live_final or final_only.")
        now = _utc_now()
        resolved_meeting_id = str(meeting_id or uuid4().hex).strip()
        if not re.fullmatch(r"[0-9a-f]{32}", resolved_meeting_id):
            raise ValueError("Meeting ID must be a 32-character lowercase UUID hex value.")
        capture_metadata = request.capture_metadata or {}
        if not isinstance(capture_metadata, dict):
            raise ValueError("Meeting capture metadata must be an object.")
        capture_metadata_json = _json(capture_metadata)
        title = request.title.strip() or f"Meeting {now[:10]}"
        try:
            with db._get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO meetings (
                        id, title, state, language, transcription_mode, live_provider, final_provider,
                        analysis_model, aec_enabled, voice_library_enabled,
                        consent_confirmed, origin, audio_retention_days, smart_turn_enabled,
                        auto_analyze, capture_metadata_json, created_at, updated_at
                    ) VALUES (?, ?, 'starting', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_meeting_id,
                        title,
                        request.language.strip() or "auto",
                        transcription_mode,
                        request.live_provider.strip() or "soniox",
                        request.final_provider.strip() or "soniox_async",
                        request.analysis_model.strip(),
                        int(request.aec_enabled),
                        int(request.voice_library_enabled),
                        int(request.consent_confirmed),
                        origin,
                        max(0, min(3650, int(request.audio_retention_days))),
                        int(request.smart_turn_enabled),
                        int(request.auto_analyze),
                        capture_metadata_json,
                        now,
                        now,
                    ),
                )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            if "idx_meetings_one_open" in str(exc) or "UNIQUE constraint failed" in str(exc):
                raise MeetingConflict("Another meeting workflow is already open.") from exc
            raise
        return self.get(resolved_meeting_id)

    def get(self, meeting_id: str) -> dict[str, Any]:
        row = db._get_connection().execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        if row is None:
            raise MeetingNotFound(meeting_id)
        return self._meeting(row)

    def rename(self, meeting_id: str, title: str) -> dict[str, Any]:
        normalized = " ".join(str(title or "").split())
        if not normalized or len(normalized) > 500:
            raise ValueError("Meeting title must contain 1 to 500 characters.")
        now = _utc_now()
        with db._get_connection() as conn:
            cursor = conn.execute(
                "UPDATE meetings SET title=?,updated_at=? WHERE id=?",
                (normalized, now, meeting_id),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                raise MeetingNotFound(meeting_id)
            # Meeting transcripts share the same durable id. Keep history and
            # transcript search aligned when the user changes the workspace title.
            conn.execute("UPDATE transcripts SET title=?,updated_at=? WHERE id=?", (normalized, now, meeting_id))
            db._sync_fts_row(conn, meeting_id)
            conn.commit()
        return self.get(meeting_id)

    def delete(self, meeting_id: str) -> bool:
        self.get(meeting_id)
        with db._get_connection() as conn:
            affected_profiles = [
                row["profile_id"]
                for row in conn.execute(
                    "SELECT DISTINCT profile_id FROM speaker_profile_observations WHERE meeting_id=?",
                    (meeting_id,),
                ).fetchall()
            ]
            cursor = conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
            for profile_id in affected_profiles:
                self._recompute_speaker_profile_conn(conn, profile_id, _utc_now())
            conn.commit()
        return bool(cursor.rowcount)

    def list(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        conn = db._get_connection()
        total = int(conn.execute("SELECT COUNT(*) FROM meetings WHERE state <> 'discarded'").fetchone()[0])
        rows = conn.execute(
            """SELECT * FROM meetings WHERE state <> 'discarded'
               ORDER BY created_at DESC LIMIT ? OFFSET ?""",
            (limit, offset),
        ).fetchall()
        return {"items": [self._meeting(row) for row in rows], "total": total, "limit": limit, "offset": offset}

    def active(self) -> dict[str, Any] | None:
        row = (
            db._get_connection()
            .execute(
                """SELECT * FROM meetings
               WHERE state IN ('starting','recording','paused','stopping','finalizing','analyzing')
               ORDER BY created_at DESC LIMIT 1"""
            )
            .fetchone()
        )
        return self._meeting(row) if row is not None else None

    def discarded_meeting_ids(self, *, limit: int = 1000) -> builtins.list[str]:
        rows = (
            db._get_connection()
            .execute(
                """SELECT id FROM meetings WHERE state='discarded'
               ORDER BY updated_at ASC,id ASC LIMIT ?""",
                (max(1, min(10_000, int(limit))),),
            )
            .fetchall()
        )
        return [str(row["id"]) for row in rows]

    def transition(
        self,
        meeting_id: str,
        new_state: str,
        *,
        error_code: str = "",
        error_message: str = "",
        capture_metadata: dict[str, Any] | None = None,
        analysis_model: str | None = None,
        capture_ended_at: datetime | None = None,
    ) -> dict[str, Any]:
        if new_state not in MEETING_STATES:
            raise InvalidMeetingTransition(f"Unknown meeting state: {new_state}")
        current = self.get(meeting_id)
        if new_state != current["state"] and new_state not in ALLOWED_TRANSITIONS[current["state"]]:
            raise InvalidMeetingTransition(f"Cannot transition {current['state']} to {new_state}.")
        now = _utc_now()
        started_at = now if new_state == "recording" and not current.get("startedAt") else current.get("startedAt")
        # This is the capture boundary, not the processing completion time.
        # Only actual capture resumption may reopen it; retries and recovery
        # must retain the original end even when processing takes days.
        ended_at = current.get("endedAt")
        if new_state == "recording":
            ended_at = None
        elif ended_at is None and (new_state in TERMINAL_STATES or new_state in {"stopping", "finalizing"}):
            ended_at = capture_ended_at.astimezone(UTC).isoformat().replace("+00:00", "Z") if capture_ended_at else now
        metadata = capture_metadata if capture_metadata is not None else current.get("captureMetadata", {})
        # A progress value belongs to exactly one processing run.  Preserve the
        # finalization -> analysis hand-off because it is one continuous
        # workflow, but never let a terminal state or retry inherit an older
        # run's percentage.
        clear_processing_progress = bool(
            new_state != current["state"] and not (current["state"] == "finalizing" and new_state == "analyzing")
        )
        with db._get_connection() as conn:
            cursor = conn.execute(
                """UPDATE meetings SET state = ?, started_at = ?, ended_at = ?, updated_at = ?,
                   error_code = ?, error_message = ?, capture_metadata_json = ?,
                   analysis_model = CASE WHEN ? THEN ? ELSE analysis_model END,
                   processing_phase = CASE WHEN ? THEN '' ELSE processing_phase END,
                   processing_progress = CASE WHEN ? THEN NULL ELSE processing_progress END,
                   processing_status = CASE WHEN ? THEN '' ELSE processing_status END,
                   processing_progress_updated_at = CASE
                       WHEN ? THEN NULL ELSE processing_progress_updated_at END
                   WHERE id = ? AND state = ?""",
                (
                    new_state,
                    started_at,
                    ended_at,
                    now,
                    error_code,
                    error_message,
                    _json(metadata),
                    int(analysis_model is not None),
                    str(analysis_model or "").strip(),
                    int(clear_processing_progress),
                    int(clear_processing_progress),
                    int(clear_processing_progress),
                    int(clear_processing_progress),
                    meeting_id,
                    current["state"],
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                raise MeetingConflict("Meeting state changed concurrently.")
            conn.commit()
        return self.get(meeting_id)

    def set_processing_progress(
        self,
        meeting_id: str,
        *,
        phase: str,
        progress: float,
        status: str,
    ) -> dict[str, Any] | None:
        """Persist one real Meeting processing checkpoint without touching sort time.

        Progress is deliberately nullable.  A processing state without a
        checkpoint means "working, exact percentage not observed yet" rather
        than zero.  Late callbacks after a state transition are ignored, and a
        callback within one phase cannot move the durable value backwards.
        """

        normalized_phase = str(phase or "").strip().lower()
        if normalized_phase not in MEETING_PROCESSING_PHASES:
            raise ValueError("Unsupported Meeting processing phase.")
        if isinstance(progress, bool):
            raise ValueError("Meeting processing progress must be a finite number.")
        try:
            normalized_progress = float(progress)
        except (TypeError, ValueError) as exc:
            raise ValueError("Meeting processing progress must be a finite number.") from exc
        if not math.isfinite(normalized_progress):
            raise ValueError("Meeting processing progress must be a finite number.")
        normalized_progress = max(0.0, min(1.0, normalized_progress))
        normalized_status = " ".join(str(status or "").split())[:240]
        expected_state = MEETING_PROCESSING_STATE_BY_PHASE[normalized_phase]
        now = _utc_now()
        conn = db._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT state,processing_phase,processing_progress,
                          processing_status,processing_progress_updated_at
                   FROM meetings WHERE id=?""",
                (meeting_id,),
            ).fetchone()
            if row is None:
                raise MeetingNotFound(meeting_id)
            if str(row["state"]) != expected_state:
                conn.commit()
                return None
            current_progress = row["processing_progress"]
            if (
                str(row["processing_phase"] or "") == normalized_phase
                and isinstance(current_progress, (int, float))
                and math.isfinite(float(current_progress))
                and float(current_progress) > normalized_progress
            ):
                conn.commit()
                return {
                    "phase": normalized_phase,
                    "progress": float(current_progress),
                    "status": str(row["processing_status"] or ""),
                    "updatedAt": str(row["processing_progress_updated_at"] or ""),
                }
            cursor = conn.execute(
                """UPDATE meetings
                   SET processing_phase=?,processing_progress=?,processing_status=?,
                       processing_progress_updated_at=?
                   WHERE id=? AND state=?""",
                (
                    normalized_phase,
                    normalized_progress,
                    normalized_status,
                    now,
                    meeting_id,
                    expected_state,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                conn.rollback()
                return None
            conn.commit()
            return {
                "phase": normalized_phase,
                "progress": normalized_progress,
                "status": normalized_status,
                "updatedAt": now,
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

    def change_final_provider_for_retry(
        self,
        meeting_id: str,
        final_provider: str,
        *,
        expected_state: str,
        expected_final_provider: str,
        allowed_providers: Iterable[str],
        final_model: str | None = None,
    ) -> str:
        """CAS one failed Meeting onto a validated final-provider choice.

        The API boundary owns the product whitelist and provider readiness
        checks. Requiring both the state and previous provider observed by that
        boundary prevents a stale retry view from silently replacing a newer
        choice. The normalized previous provider is returned so the caller can
        restore it if later retry reservation work does not complete.
        """
        target_provider = str(final_provider or "").strip().lower()
        observed_provider = str(expected_final_provider or "").strip().lower()
        observed_state = str(expected_state or "").strip().lower()
        if not observed_state:
            raise ValueError("Expected Meeting state is required.")
        if not observed_provider:
            raise ValueError("Expected final transcription provider is required.")
        if isinstance(allowed_providers, (str, bytes)):
            raise ValueError("Allowed final transcription providers must be a collection.")
        normalized_allowed = {
            str(provider or "").strip().lower() for provider in allowed_providers if str(provider or "").strip()
        }
        if not target_provider or target_provider not in normalized_allowed:
            raise ValueError("Unsupported final meeting transcription provider.")

        now = _utc_now()
        with db._get_connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """SELECT state,final_provider,capture_metadata_json
                       FROM meetings WHERE id=?""",
                    (meeting_id,),
                ).fetchone()
                if row is None:
                    raise MeetingNotFound(meeting_id)
                current_state = str(row["state"] or "").strip().lower()
                stored_provider = str(row["final_provider"] or "")
                current_provider = stored_provider.strip().lower()
                if current_state != observed_state:
                    raise MeetingConflict(
                        "Meeting state changed before the final transcription provider could be reserved."
                    )
                if current_state not in FINAL_PROVIDER_RETRY_STATES:
                    raise MeetingConflict(
                        "Final transcription provider changes require a recoverable failed Meeting state."
                    )
                if current_provider != observed_provider:
                    raise MeetingConflict("Meeting final transcription provider changed concurrently.")
                metadata = _loads(row["capture_metadata_json"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                if target_provider == current_provider:
                    conn.commit()
                    return current_provider
                if metadata.get("reprocessKind") == "full_transcript" and final_model is None:
                    raise ValueError("A full Meeting reprocess provider change requires its frozen model.")
                if final_model is not None and metadata.get("reprocessKind") == "full_transcript":
                    metadata["reprocessFinalModel"] = str(final_model).strip()
                cursor = conn.execute(
                    """UPDATE meetings SET final_provider=?,capture_metadata_json=?,updated_at=?
                       WHERE id=? AND state=? AND final_provider=?""",
                    (
                        target_provider,
                        _json(metadata),
                        now,
                        meeting_id,
                        str(row["state"]),
                        stored_provider,
                    ),
                )
                if int(cursor.rowcount or 0) != 1:
                    raise MeetingConflict("Meeting changed before the final transcription provider could be reserved.")
                conn.commit()
                return current_provider
            except Exception:
                conn.rollback()
                raise

    def reserve_full_reprocess(
        self,
        meeting_id: str,
        *,
        final_provider: str,
        final_model: str = "",
        analysis_model: str,
        voice_library_enabled: bool,
    ) -> dict[str, Any]:
        """CAS a completed Meeting into a non-destructive full reprocess attempt.

        The API checks retained multitrack capability before this boundary.
        Existing canonical rows and outputs remain readable until the normal
        finalizer's atomic artifact commit succeeds.
        """

        provider = str(final_provider or "").strip().lower()
        model = str(analysis_model or "").strip()
        if not provider:
            raise ValueError("Final transcription provider is required.")
        now = _utc_now()
        with db._get_connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """SELECT state,final_provider,capture_metadata_json
                       FROM meetings WHERE id=?""",
                    (meeting_id,),
                ).fetchone()
                if row is None:
                    raise MeetingNotFound(f"Meeting not found: {meeting_id}")
                previous_state = str(row["state"])
                if previous_state not in {"ready", "analysis_failed"}:
                    raise MeetingConflict("Only a completed Meeting can start full transcript reprocessing.")
                metadata = _loads(row["capture_metadata_json"], {})
                if not isinstance(metadata, dict):
                    metadata = {}
                metadata["reprocessRequestedAt"] = now
                metadata["reprocessKind"] = "full_transcript"
                metadata["reprocessPreviousProvider"] = str(row["final_provider"] or "")
                metadata["reprocessPreviousState"] = previous_state
                metadata["reprocessFinalModel"] = str(final_model or "").strip()
                cursor = conn.execute(
                    """UPDATE meetings SET state='finalizing',final_provider=?,
                       analysis_model=?,voice_library_enabled=?,updated_at=?,
                       error_code='',error_message='',capture_metadata_json=?,
                       processing_phase='',processing_progress=NULL,
                       processing_status='',processing_progress_updated_at=NULL
                       WHERE id=? AND state=?""",
                    (
                        provider,
                        model,
                        1 if voice_library_enabled else 0,
                        now,
                        _json(metadata),
                        meeting_id,
                        previous_state,
                    ),
                )
                if int(cursor.rowcount or 0) != 1:
                    raise MeetingConflict("Meeting state changed concurrently.")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self.get(meeting_id)

    def add_note(self, meeting_id: str, body: str, *, at_ms: int | None = None) -> dict[str, Any]:
        self.get(meeting_id)
        body = _normalized_meeting_note_body(body)
        if not body:
            raise ValueError("Meeting note cannot be empty.")
        now = _utc_now()
        note_id = uuid4().hex
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO meeting_notes(id, meeting_id, body, at_ms, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (note_id, meeting_id, body, at_ms, now, now),
            )
            conn.commit()
        return {"id": note_id, "meetingId": meeting_id, "body": body, "atMs": at_ms, "createdAt": now, "updatedAt": now}

    def put_note(
        self,
        meeting_id: str,
        note_id: str,
        body: str,
        *,
        at_ms: int | None = None,
        writer_id: str | None = None,
        write_generation: int | None = None,
    ) -> dict[str, Any]:
        self.get(meeting_id)
        note_id = note_id.strip()[:96]
        body = _normalized_meeting_note_body(body)
        if not note_id:
            raise ValueError("Meeting note id is required.")
        if (writer_id is None) != (write_generation is None):
            raise ValueError("Meeting note writerId and writeGeneration must be supplied together.")
        ordered_write = writer_id is not None
        if ordered_write:
            writer_id = str(writer_id).strip()
            if not _MEETING_NOTE_WRITER_ID_RE.fullmatch(writer_id):
                raise ValueError("Invalid meeting note writerId.")
            if (
                isinstance(write_generation, bool)
                or not isinstance(write_generation, int)
                or not 0 < write_generation <= MAX_MEETING_NOTE_WRITE_GENERATION
            ):
                raise ValueError("Invalid meeting note writeGeneration.")
        now = _utc_now()
        with db._get_connection() as conn:
            if ordered_write:
                conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    """SELECT id,meeting_id,body,at_ms,created_at,updated_at
                       FROM meeting_notes WHERE meeting_id = ? AND id = ?""",
                    (meeting_id, note_id),
                ).fetchone()
                current_head = (
                    conn.execute(
                        """SELECT writer_id,generation,updated_at
                           FROM meeting_note_write_heads
                           WHERE meeting_id = ? AND note_id = ?""",
                        (meeting_id, note_id),
                    ).fetchone()
                    if ordered_write
                    else None
                )
                if (
                    current_head is not None
                    and write_generation is not None
                    and write_generation <= int(current_head["generation"])
                ):
                    conn.commit()
                    if existing is not None:
                        return {
                            "id": existing["id"],
                            "meetingId": existing["meeting_id"],
                            "body": existing["body"],
                            "atMs": existing["at_ms"],
                            "createdAt": existing["created_at"],
                            "updatedAt": existing["updated_at"],
                            "writeApplied": False,
                            "writeGeneration": int(current_head["generation"]),
                        }
                    head_updated_at = str(current_head["updated_at"])
                    return {
                        "id": note_id,
                        "meetingId": meeting_id,
                        "body": "",
                        "atMs": None,
                        "createdAt": head_updated_at,
                        "updatedAt": head_updated_at,
                        "writeApplied": False,
                        "writeGeneration": int(current_head["generation"]),
                    }

                created_at = existing["created_at"] if existing else now
                if ordered_write:
                    conn.execute(
                        """INSERT INTO meeting_note_write_heads(
                               meeting_id,note_id,writer_id,generation,updated_at
                           ) VALUES (?,?,?,?,?)
                           ON CONFLICT(meeting_id,note_id) DO UPDATE SET
                               writer_id=excluded.writer_id,
                               generation=excluded.generation,
                               updated_at=excluded.updated_at""",
                        (meeting_id, note_id, writer_id, write_generation, now),
                    )
                if not body:
                    conn.execute(
                        "DELETE FROM meeting_notes WHERE meeting_id = ? AND id = ?",
                        (meeting_id, note_id),
                    )
                else:
                    conn.execute(
                        """INSERT INTO meeting_notes(
                               id,meeting_id,body,at_ms,created_at,updated_at
                           ) VALUES (?,?,?,?,?,?)
                           ON CONFLICT(meeting_id,id) DO UPDATE SET
                               body=excluded.body,
                               at_ms=excluded.at_ms,
                               updated_at=excluded.updated_at""",
                        (note_id, meeting_id, body, at_ms, created_at, now),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        result: dict[str, Any] = {
            "id": note_id,
            "meetingId": meeting_id,
            "body": body,
            "atMs": at_ms,
            "createdAt": created_at,
            "updatedAt": now,
        }
        if ordered_write:
            result["writeApplied"] = True
            result["writeGeneration"] = write_generation
        return result

    def add_audio_chunk(
        self,
        meeting_id: str,
        *,
        source: str,
        sequence: int,
        relative_path: str,
        started_at_ms: int,
        ended_at_ms: int,
        state: str = "complete",
        sha256: str = "",
    ) -> dict[str, Any]:
        """Compatibility wrapper for owners of an already durable audio file."""
        if state not in {"prepared", "complete"}:
            raise ValueError("Meeting audio chunks may only be prepared or complete.")
        # Historical store callers did not always supply a digest. Capture and
        # recovery never use this sentinel; their prepared rows require the
        # checksum calculated from the fsynced file.
        sha256 = sha256 or ("0" * 64)
        if not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
            sha256 = hashlib.sha256(str(sha256).encode("utf-8")).hexdigest()
        prepared = self.prepare_audio_chunk(
            meeting_id,
            source=source,
            sequence=sequence,
            relative_path=relative_path,
            started_at_ms=started_at_ms,
            ended_at_ms=ended_at_ms,
            sha256=sha256,
            _allow_legacy_path=True,
        )
        if state == "prepared":
            return prepared
        return self.complete_audio_chunk(
            meeting_id,
            source=source,
            sequence=sequence,
            expected_sha256=sha256,
        )

    def prepare_audio_chunk(
        self,
        meeting_id: str,
        *,
        source: str,
        sequence: int,
        relative_path: str,
        started_at_ms: int,
        ended_at_ms: int,
        sha256: str,
        _allow_legacy_path: bool = False,
    ) -> dict[str, Any]:
        """Reserve an immutable chunk identity before publishing its final name."""
        self.get(meeting_id)
        if source not in {"microphone", "system", "mic_clean"}:
            raise ValueError("Invalid meeting audio source.")
        sequence = int(sequence)
        if sequence < 0:
            raise ValueError("Meeting audio sequence must be non-negative.")
        started_at_ms = max(0, int(started_at_ms))
        ended_at_ms = int(ended_at_ms)
        if ended_at_ms <= started_at_ms:
            raise ValueError("Meeting audio chunk must have a positive duration.")
        relative_path = str(relative_path).replace("\\", "/").strip("/")
        expected_relative_path = (Path(meeting_id) / "audio" / f"{source}-{sequence:06d}.wav").as_posix()
        if not _allow_legacy_path and relative_path != expected_relative_path:
            raise ValueError("Meeting audio chunk path is not canonical.")
        sha256 = str(sha256).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Meeting audio chunk requires a SHA-256 digest.")
        now = _utc_now()
        chunk_id = uuid4().hex
        with db._get_connection() as conn:
            try:
                conn.execute(
                    """INSERT INTO meeting_audio_chunks
                       (id,meeting_id,source,sequence,relative_path,started_at_ms,
                        ended_at_ms,state,sha256,created_at)
                       VALUES (?,?,?,?,?,?,?,'prepared',?,?)""",
                    (
                        chunk_id,
                        meeting_id,
                        source,
                        sequence,
                        relative_path,
                        started_at_ms,
                        ended_at_ms,
                        sha256,
                        now,
                    ),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                raise MeetingConflict(f"Meeting audio sequence {source}:{sequence} is already reserved.") from exc
        return {
            "id": chunk_id,
            "meetingId": meeting_id,
            "source": source,
            "sequence": sequence,
            "relativePath": relative_path,
            "startedAtMs": started_at_ms,
            "endedAtMs": ended_at_ms,
            "state": "prepared",
            "sha256": sha256,
            "createdAt": now,
        }

    @staticmethod
    def _checkpoint_frontiers_conn(
        conn: sqlite3.Connection, meeting_id: str
    ) -> tuple[dict[str, int], dict[str, int], int]:
        rows = conn.execute(
            """SELECT source,MAX(ended_at_ms) AS frontier
               FROM meeting_audio_chunks
               WHERE meeting_id=? AND state='complete'
               GROUP BY source""",
            (meeting_id,),
        ).fetchall()
        physical = {str(row["source"]): max(0, int(row["frontier"])) for row in rows if int(row["frontier"] or 0) > 0}
        logical: dict[str, int] = {}
        microphone_frontier = max(physical.get("microphone", 0), physical.get("mic_clean", 0))
        if microphone_frontier:
            logical["microphone"] = microphone_frontier
        if physical.get("system", 0):
            logical["system"] = physical["system"]
        cutoff_ms = min(logical.values()) if logical else 0
        return physical, logical, cutoff_ms

    @classmethod
    def _write_transcript_checkpoint_conn(
        cls,
        conn: sqlite3.Connection,
        meeting_id: str,
        sequence: int,
        now: str,
    ) -> None:
        physical, logical, cutoff_ms = cls._checkpoint_frontiers_conn(conn, meeting_id)
        commit_ordinal = int(
            conn.execute(
                """SELECT COALESCE(MAX(commit_ordinal),0)+1
               FROM meeting_transcript_checkpoints WHERE meeting_id=?""",
                (meeting_id,),
            ).fetchone()[0]
        )

        # Delta checkpoints point directly at checksum-valid compact bases.
        # The second base/tail is recovery redundancy for a single corrupt row;
        # neither path forms an unbounded chain.
        base_rows: builtins.list[sqlite3.Row] = []
        if int(sequence) % TRANSCRIPT_CHECKPOINT_BASE_INTERVAL != 0:
            candidates = conn.execute(
                """SELECT sequence,segment_count,frontiers_json,snapshot_json,snapshot_sha256
                   FROM meeting_transcript_checkpoints
                   WHERE meeting_id=? AND sequence<>?
                   ORDER BY commit_ordinal DESC,updated_at DESC""",
                (meeting_id, int(sequence)),
            ).fetchall()
            for candidate in candidates:
                raw = str(candidate["snapshot_json"])
                if hashlib.sha256(raw.encode("utf-8")).hexdigest() != candidate["snapshot_sha256"]:
                    continue
                payload = _loads(raw, None)
                if (
                    isinstance(payload, dict)
                    and payload.get("schemaVersion") == TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION
                    and payload.get("kind") == "full"
                    and isinstance(payload.get("segments"), list)
                    and len(payload["segments"]) == int(candidate["segment_count"])
                    and _json(payload.get("frontiers")) == str(candidate["frontiers_json"])
                ):
                    base_rows.append(candidate)
                    if len(base_rows) == 2:
                        break

        checkpoint_kind = "delta" if base_rows else "full"

        def segment_watermarks(base: sqlite3.Row | None) -> dict[str, int]:
            base_frontiers = _loads(base["frontiers_json"], {}) if base is not None else {}
            raw = base_frontiers.get("segments", {}) if isinstance(base_frontiers, dict) else {}
            return {source: int(raw.get(source, -1)) for source in ("microphone", "system", "mixed")}

        def rows_since(base: sqlite3.Row | None) -> builtins.list[sqlite3.Row]:
            if base is None:
                return list(
                    conn.execute(
                        """SELECT id,source,speaker_id,speaker_label,start_ms,end_ms,text,confidence,
                              alignment_quality,sequence
                       FROM meeting_segments
                       WHERE meeting_id=? AND revision='live' AND is_final=1
                       ORDER BY start_ms,sequence,id""",
                        (meeting_id,),
                    ).fetchall()
                )
            watermarks = segment_watermarks(base)
            selected: builtins.list[sqlite3.Row] = []
            for source in ("microphone", "system", "mixed"):
                frontier = logical.get(source, 0) if source != "mixed" else cutoff_ms
                if frontier <= 0:
                    continue
                selected.extend(
                    conn.execute(
                        """SELECT id,source,speaker_id,speaker_label,start_ms,end_ms,text,confidence,
                              alignment_quality,sequence
                       FROM meeting_segments
                       WHERE meeting_id=? AND revision='live' AND is_final=1
                         AND source=? AND sequence>? AND end_ms<=?
                       ORDER BY start_ms,sequence,id""",
                        (meeting_id, source, watermarks[source], frontier),
                    ).fetchall()
                )
            selected.sort(key=lambda row: (int(row["start_ms"]), int(row["sequence"]), str(row["id"])))
            return selected

        def serialize_tail(
            rows: builtins.list[sqlite3.Row], base: sqlite3.Row | None
        ) -> tuple[builtins.list[dict[str, Any]], dict[str, int]]:
            watermarks = segment_watermarks(base)
            items: builtins.list[dict[str, Any]] = []
            for row in rows:
                source = str(row["source"])
                end_ms = max(0, int(row["end_ms"]))
                frontier = logical.get(source, 0) if source in {"microphone", "system"} else cutoff_ms
                if frontier <= 0 or end_ms > frontier:
                    continue
                items.append(
                    {
                        "id": row["id"],
                        "source": source,
                        "speakerId": row["speaker_id"],
                        "speakerLabel": row["speaker_label"],
                        "startMs": row["start_ms"],
                        "endMs": row["end_ms"],
                        "durationMs": max(0, end_ms - int(row["start_ms"])),
                        "text": row["text"],
                        "confidence": row["confidence"],
                        "alignmentQuality": row["alignment_quality"],
                        "sequence": row["sequence"],
                    }
                )
                watermarks[source] = max(watermarks.get(source, -1), int(row["sequence"]))
            return items, watermarks

        primary_base = base_rows[0] if base_rows else None
        snapshot, segment_frontiers = serialize_tail(rows_since(primary_base), primary_base)
        base_sequence = int(primary_base["sequence"]) if primary_base is not None else None
        base_segment_count = int(primary_base["segment_count"]) if primary_base is not None else 0
        total_segment_count = len(snapshot) if primary_base is None else base_segment_count + len(snapshot)

        fallback_base = base_rows[1] if len(base_rows) > 1 else None
        fallback_snapshot: builtins.list[dict[str, Any]] = []
        fallback_base_sequence: int | None = None
        if fallback_base is not None:
            fallback_snapshot, _fallback_frontiers = serialize_tail(rows_since(fallback_base), fallback_base)
            fallback_total = int(fallback_base["segment_count"]) + len(fallback_snapshot)
            if fallback_total == total_segment_count:
                fallback_base_sequence = int(fallback_base["sequence"])
            else:
                fallback_snapshot = []
        frontiers = {
            "logical": logical,
            "physical": physical,
            "segments": segment_frontiers,
        }
        snapshot_json = _json(
            {
                "schemaVersion": TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION,
                "kind": checkpoint_kind,
                "baseSequence": base_sequence,
                "fallbackBaseSequence": fallback_base_sequence,
                "frontiers": frontiers,
                "totalSegmentCount": total_segment_count,
                "segments": snapshot,
                "fallbackSegments": fallback_snapshot,
            }
        )
        snapshot_sha256 = hashlib.sha256(snapshot_json.encode()).hexdigest()
        source_rows = conn.execute(
            """SELECT DISTINCT source FROM meeting_audio_chunks
               WHERE meeting_id=? AND sequence=? AND state='complete' ORDER BY source""",
            (meeting_id, sequence),
        ).fetchall()
        checkpoint_id = hashlib.sha256(f"{meeting_id}\0{sequence}".encode()).hexdigest()[:32]
        conn.execute(
            """INSERT INTO meeting_transcript_checkpoints
               (id,meeting_id,sequence,cutoff_ms,segment_count,sources_json,
                frontiers_json,commit_ordinal,snapshot_json,snapshot_sha256,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(meeting_id,sequence) DO UPDATE SET
               cutoff_ms=excluded.cutoff_ms,segment_count=excluded.segment_count,
               sources_json=excluded.sources_json,frontiers_json=excluded.frontiers_json,
               commit_ordinal=excluded.commit_ordinal,
               snapshot_json=excluded.snapshot_json,
               snapshot_sha256=excluded.snapshot_sha256,updated_at=excluded.updated_at""",
            (
                checkpoint_id,
                meeting_id,
                sequence,
                cutoff_ms,
                total_segment_count,
                _json([row["source"] for row in source_rows]),
                _json(frontiers),
                commit_ordinal,
                snapshot_json,
                snapshot_sha256,
                now,
                now,
            ),
        )
        checkpoint_rows = conn.execute(
            """SELECT id,commit_ordinal,segment_count,frontiers_json,
                      snapshot_json,snapshot_sha256
               FROM meeting_transcript_checkpoints WHERE meeting_id=?
               ORDER BY commit_ordinal DESC""",
            (meeting_id,),
        ).fetchall()
        valid_fulls: builtins.list[sqlite3.Row] = []
        for checkpoint_row in checkpoint_rows:
            raw = str(checkpoint_row["snapshot_json"])
            if hashlib.sha256(raw.encode("utf-8")).hexdigest() != checkpoint_row["snapshot_sha256"]:
                continue
            payload = _loads(raw, None)
            if (
                isinstance(payload, dict)
                and payload.get("schemaVersion") == TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION
                and payload.get("kind") == "full"
                and isinstance(payload.get("segments"), list)
                and len(payload["segments"]) == int(checkpoint_row["segment_count"])
                and _json(payload.get("frontiers")) == str(checkpoint_row["frontiers_json"])
            ):
                valid_fulls.append(checkpoint_row)
                if len(valid_fulls) == 2:
                    break
        if len(valid_fulls) == 2:
            oldest_retained_commit = int(valid_fulls[-1]["commit_ordinal"])
            tombstone = _json(
                {
                    "schemaVersion": TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION,
                    "kind": "pruned",
                }
            )
            tombstone_sha256 = hashlib.sha256(tombstone.encode("utf-8")).hexdigest()
            conn.execute(
                """UPDATE meeting_transcript_checkpoints
                   SET snapshot_json=?,snapshot_sha256=?
                   WHERE meeting_id=? AND commit_ordinal<?
                     AND id NOT IN (?,?)""",
                (
                    tombstone,
                    tombstone_sha256,
                    meeting_id,
                    oldest_retained_commit,
                    str(valid_fulls[0]["id"]),
                    str(valid_fulls[1]["id"]),
                ),
            )

    def complete_audio_chunk(
        self,
        meeting_id: str,
        *,
        source: str,
        sequence: int,
        expected_sha256: str = "",
    ) -> dict[str, Any]:
        """Atomically complete a prepared row and its transcript checkpoint."""
        self.get(meeting_id)
        now = _utc_now()
        with db._get_connection() as conn:
            row = conn.execute(
                """SELECT * FROM meeting_audio_chunks
                   WHERE meeting_id=? AND source=? AND sequence=?""",
                (meeting_id, source, int(sequence)),
            ).fetchone()
            if row is None:
                raise MeetingNotFound("Prepared meeting audio chunk not found.")
            if expected_sha256 and str(row["sha256"]) != str(expected_sha256).lower():
                raise MeetingConflict("Prepared meeting audio checksum changed.")
            if row["state"] == "complete":
                return self._audio_chunk_dict(row)
            if row["state"] != "prepared":
                raise MeetingConflict(f"Meeting audio chunk cannot complete from {row['state']}.")
            cursor = conn.execute(
                "UPDATE meeting_audio_chunks SET state='complete' WHERE id=? AND state='prepared'",
                (row["id"],),
            )
            if cursor.rowcount != 1:
                conn.rollback()
                raise MeetingConflict("Prepared meeting audio chunk changed concurrently.")
            self._write_transcript_checkpoint_conn(conn, meeting_id, int(sequence), now)
            conn.commit()
            completed = conn.execute("SELECT * FROM meeting_audio_chunks WHERE id=?", (row["id"],)).fetchone()
            checkpoint = conn.execute(
                """SELECT id,meeting_id,sequence,cutoff_ms,segment_count,sources_json,
                          frontiers_json,commit_ordinal,snapshot_sha256,created_at,updated_at
                   FROM meeting_transcript_checkpoints
                   WHERE meeting_id=? AND sequence=?""",
                (meeting_id, int(sequence)),
            ).fetchone()
        result = self._audio_chunk_dict(completed)
        if checkpoint is not None:
            result["transcriptCheckpoint"] = self._checkpoint_dict(checkpoint)
        return result

    @staticmethod
    def _audio_chunk_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "meetingId": row["meeting_id"],
            "source": row["source"],
            "sequence": row["sequence"],
            "relativePath": row["relative_path"],
            "startedAtMs": row["started_at_ms"],
            "endedAtMs": row["ended_at_ms"],
            "state": row["state"],
            "sha256": row["sha256"],
            "createdAt": row["created_at"],
        }

    def _transcript_checkpoints_conn(self, conn: sqlite3.Connection, meeting_id: str) -> builtins.list[dict[str, Any]]:
        rows = conn.execute(
            """SELECT id,meeting_id,sequence,cutoff_ms,segment_count,sources_json,frontiers_json,
                      commit_ordinal,
                      snapshot_sha256,created_at,updated_at
               FROM meeting_transcript_checkpoints WHERE meeting_id=?
               ORDER BY sequence""",
            (meeting_id,),
        ).fetchall()
        return [self._checkpoint_dict(row) for row in rows]

    def transcript_checkpoints(self, meeting_id: str) -> builtins.list[dict[str, Any]]:
        """Return redacted checkpoint metadata; transcript snapshot text stays internal."""
        self.get(meeting_id)
        return self._transcript_checkpoints_conn(db._get_connection(), meeting_id)

    @staticmethod
    def _checkpoint_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "meetingId": row["meeting_id"],
            "sequence": row["sequence"],
            "cutoffMs": row["cutoff_ms"],
            "segmentCount": row["segment_count"],
            "sources": _loads(row["sources_json"], []),
            "frontiers": _loads(row["frontiers_json"], {}),
            "commitOrdinal": row["commit_ordinal"],
            "snapshotSha256": row["snapshot_sha256"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _pcm_wav_duration_ms(path: Path) -> int | None:
        try:
            with wave.open(str(path), "rb") as reader:
                if (
                    reader.getnchannels() != 1
                    or reader.getsampwidth() != 2
                    or reader.getframerate() != 16_000
                    or reader.getcomptype() != "NONE"
                    or reader.getnframes() <= 0
                ):
                    return None
                return round(reader.getnframes() * 1000 / reader.getframerate())
        except EOFError, OSError, wave.Error:
            return None

    @staticmethod
    def _quarantine_audio_file(path: Path) -> Path:
        quarantine = path.parent / "quarantine"
        quarantine.mkdir(parents=True, exist_ok=True)
        destination = quarantine / path.name
        if destination.exists():
            suffix = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:8]
            destination = quarantine / f"{path.stem}-{suffix}{path.suffix}"
            counter = 1
            while destination.exists():
                destination = quarantine / f"{path.stem}-{suffix}-{counter}{path.suffix}"
                counter += 1
        shutil.move(str(path), str(destination))
        return destination

    def _legacy_orphan_start_ms(self, meeting_id: str, source: str, sequence: int) -> int | None:
        conn = db._get_connection()
        if sequence == 0:
            existing = conn.execute(
                "SELECT COUNT(*) FROM meeting_audio_chunks WHERE meeting_id=? AND source=?",
                (meeting_id, source),
            ).fetchone()[0]
            gaps = conn.execute(
                """SELECT COUNT(*) FROM meeting_audio_gaps
                   WHERE meeting_id=? AND source IN (?, 'all')""",
                (meeting_id, source),
            ).fetchone()[0]
            return 0 if int(existing) == 0 and int(gaps) == 0 else None
        previous = conn.execute(
            """SELECT ended_at_ms FROM meeting_audio_chunks
               WHERE meeting_id=? AND source=? AND sequence=? AND state='complete'""",
            (meeting_id, source, sequence - 1),
        ).fetchone()
        if previous is None:
            return None
        previous_end = int(previous["ended_at_ms"])
        gap_end = int(
            conn.execute(
                """SELECT COALESCE(MAX(ended_at_ms),0) FROM meeting_audio_gaps
               WHERE meeting_id=? AND source IN (?, 'all') AND started_at_ms>=?""",
                (meeting_id, source, previous_end),
            ).fetchone()[0]
        )
        return max(previous_end, gap_end)

    def reconcile_audio_chunks(self, meetings_root: Path) -> dict[str, int]:
        """Recover prepared commits and conservatively handle rowless files.

        The database checksum binds a prepared partial/final file to its exact
        sequence. Unknown files are never promoted over an existing sequence.
        Legacy rowless finals are adopted only when their complete timeline can
        be reconstructed without guessing.
        """
        root = Path(meetings_root).resolve()
        result = {"completed": 0, "adopted": 0, "quarantined": 0, "deferred": 0}
        if not root.is_dir():
            return result
        try:
            prepared_rows = (
                db._get_connection()
                .execute("SELECT * FROM meeting_audio_chunks WHERE state='prepared' ORDER BY created_at,id")
                .fetchall()
            )
        except sqlite3.OperationalError:
            prepared_rows = []

        prepared_partials: set[Path] = set()
        for row in prepared_rows:
            meeting_id = str(row["meeting_id"])
            # The caller may be reconciling a staging/test root backed by the
            # shared process database. Never mutate rows outside that root.
            if not (root / meeting_id).is_dir():
                continue
            source = str(row["source"])
            sequence = int(row["sequence"])
            expected_relative = (Path(meeting_id) / "audio" / f"{source}-{sequence:06d}.wav").as_posix()
            if str(row["relative_path"]).replace("\\", "/") != expected_relative:
                supplied = (root / str(row["relative_path"])).resolve()
                if supplied.is_relative_to(root) and supplied.is_file():
                    self._quarantine_audio_file(supplied)
                    result["quarantined"] += 1
                self.quarantine_audio_chunk(meeting_id, str(row["id"]), reason="prepared_path_not_canonical")
                result["quarantined"] += 1
                continue
            final_path = root / Path(expected_relative)
            partial_path = final_path.with_name(final_path.name.removesuffix(".wav") + ".partial.wav")
            prepared_partials.add(partial_path.resolve())
            expected_duration = int(row["ended_at_ms"]) - int(row["started_at_ms"])
            expected_sha256 = str(row["sha256"])

            def valid(
                path: Path,
                expected_duration: int = expected_duration,
                expected_sha256: str = expected_sha256,
            ) -> bool:
                duration = self._pcm_wav_duration_ms(path)
                return (
                    duration is not None
                    and abs(duration - expected_duration) <= 1
                    and self._sha256_file(path) == expected_sha256
                )

            final_exists = final_path.is_file()
            partial_exists = partial_path.is_file()
            final_valid = final_exists and valid(final_path)
            partial_valid = partial_exists and valid(partial_path)
            if final_valid:
                if partial_exists:
                    self._quarantine_audio_file(partial_path)
                    result["quarantined"] += 1
                try:
                    self.complete_audio_chunk(
                        meeting_id,
                        source=source,
                        sequence=sequence,
                        expected_sha256=str(row["sha256"]),
                    )
                    result["completed"] += 1
                except sqlite3.Error, MeetingStoreError:
                    result["deferred"] += 1
                continue
            if partial_valid and not final_exists:
                try:
                    partial_path.rename(final_path)
                    self.complete_audio_chunk(
                        meeting_id,
                        source=source,
                        sequence=sequence,
                        expected_sha256=str(row["sha256"]),
                    )
                    result["completed"] += 1
                except OSError, sqlite3.Error, MeetingStoreError:
                    result["deferred"] += 1
                continue
            for candidate in (partial_path, final_path):
                if candidate.is_file():
                    self._quarantine_audio_file(candidate)
                    result["quarantined"] += 1
            self.quarantine_audio_chunk(meeting_id, str(row["id"]), reason="prepared_audio_missing_or_corrupt")

        # A partial without a prepared row cannot prove its sequence or digest.
        for partial_path in root.glob("*/audio/*.partial.wav"):
            if partial_path.resolve() in prepared_partials:
                continue
            self._quarantine_audio_file(partial_path)
            result["quarantined"] += 1

        try:
            referenced = {
                str(row["relative_path"]).replace("\\", "/")
                for row in db._get_connection().execute("SELECT relative_path FROM meeting_audio_chunks").fetchall()
            }
        except sqlite3.OperationalError:
            referenced = set()
        name_pattern = re.compile(r"^(microphone|system|mic_clean)-(\d{6})\.wav$")
        for final_path in root.glob("*/audio/*.wav"):
            relative = final_path.relative_to(root).as_posix()
            if relative in referenced:
                continue
            match = name_pattern.fullmatch(final_path.name)
            meeting_id = final_path.parent.parent.name
            if match is None:
                self._quarantine_audio_file(final_path)
                result["quarantined"] += 1
                continue
            source, raw_sequence = match.groups()
            sequence = int(raw_sequence)
            try:
                self.get(meeting_id)
            except MeetingNotFound:
                self._quarantine_audio_file(final_path)
                result["quarantined"] += 1
                continue
            if sequence != self.next_audio_chunk_sequence(meeting_id, source):
                self._quarantine_audio_file(final_path)
                result["quarantined"] += 1
                continue
            duration_ms = self._pcm_wav_duration_ms(final_path)
            start_ms = self._legacy_orphan_start_ms(meeting_id, source, sequence)
            if duration_ms is None or start_ms is None:
                self._quarantine_audio_file(final_path)
                result["quarantined"] += 1
                continue
            digest = self._sha256_file(final_path)
            try:
                self.prepare_audio_chunk(
                    meeting_id,
                    source=source,
                    sequence=sequence,
                    relative_path=relative,
                    started_at_ms=start_ms,
                    ended_at_ms=start_ms + duration_ms,
                    sha256=digest,
                )
                self.complete_audio_chunk(
                    meeting_id,
                    source=source,
                    sequence=sequence,
                    expected_sha256=digest,
                )
                result["adopted"] += 1
            except sqlite3.Error, MeetingStoreError:
                result["deferred"] += 1
        return result

    def add_audio_asset(
        self,
        meeting_id: str,
        *,
        kind: str,
        relative_path: str,
        codec: str,
        sample_rate: int | None,
        channels: int | None,
        duration_ms: int | None,
        byte_size: int,
        sha256: str,
        track_manifest: Iterable[dict[str, Any]],
        track_manifest_version: int = AUDIO_ASSET_TRACK_MANIFEST_VERSION,
        equality_verified: bool = False,
    ) -> dict[str, Any]:
        self.get(meeting_id)
        kind = str(kind or "").strip()
        relative_path = str(relative_path or "").strip().replace("\\", "/")
        codec = str(codec or "").strip().lower()
        sha256 = str(sha256 or "").strip().lower()
        if not kind or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", kind):
            raise ValueError("Invalid meeting audio asset kind.")
        path_parts = relative_path.split("/")
        windows_path = PureWindowsPath(relative_path)
        if (
            not relative_path
            or "\0" in relative_path
            or any(part in {"", "."} for part in path_parts)
            or PurePosixPath(relative_path).is_absolute()
            or windows_path.is_absolute()
            or bool(windows_path.drive)
            or ".." in PurePosixPath(relative_path).parts
        ):
            raise ValueError("Meeting audio asset path must be relative and traversal-free.")
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", codec):
            raise ValueError("Invalid meeting audio asset codec.")
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
            raise ValueError("Meeting audio asset sample rate must be positive.")
        if isinstance(channels, bool) or not isinstance(channels, int) or channels <= 0:
            raise ValueError("Meeting audio asset channels must be positive.")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms <= 0:
            raise ValueError("Meeting audio asset duration must be positive.")
        if isinstance(byte_size, bool) or not isinstance(byte_size, int) or byte_size <= 0:
            raise ValueError("Meeting audio asset byte size must be positive.")
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise ValueError("Meeting audio asset SHA-256 is invalid.")
        manifest = self._validated_audio_track_manifest(
            track_manifest,
            version=track_manifest_version,
            asset_codec=codec,
            asset_sample_rate=sample_rate,
            asset_channels=channels,
        )
        if not isinstance(equality_verified, bool):
            raise ValueError("Meeting audio asset equality verification must be boolean.")
        if equality_verified and not all(item["equalityVerified"] for item in manifest):
            raise ValueError("Meeting audio asset equality requires every track to be verified.")
        asset_id, now = uuid4().hex, _utc_now()
        with db._get_connection() as conn:
            conn.execute(
                """INSERT INTO meeting_audio_assets
                   (id,meeting_id,kind,relative_path,codec,sample_rate,channels,duration_ms,
                    byte_size,sha256,track_manifest_version,track_manifest_json,
                    equality_verified,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(meeting_id,kind,relative_path) DO UPDATE SET
                   codec=excluded.codec,sample_rate=excluded.sample_rate,channels=excluded.channels,
                   duration_ms=excluded.duration_ms,byte_size=excluded.byte_size,sha256=excluded.sha256,
                   track_manifest_version=excluded.track_manifest_version,
                   track_manifest_json=excluded.track_manifest_json,
                   equality_verified=excluded.equality_verified""",
                (
                    asset_id,
                    meeting_id,
                    kind,
                    relative_path,
                    codec,
                    sample_rate,
                    channels,
                    duration_ms,
                    byte_size,
                    sha256,
                    track_manifest_version,
                    _json(manifest),
                    int(equality_verified),
                    now,
                ),
            )
            row = conn.execute(
                """SELECT * FROM meeting_audio_assets
                   WHERE meeting_id=? AND kind=? AND relative_path=?""",
                (meeting_id, kind, relative_path),
            ).fetchone()
            conn.commit()
        return self._audio_asset_from_row(row)

    @staticmethod
    def _validated_audio_track_manifest(
        track_manifest: Iterable[dict[str, Any]],
        *,
        version: int,
        asset_codec: str,
        asset_sample_rate: int,
        asset_channels: int,
    ) -> builtins.list[dict[str, Any]]:
        if isinstance(version, bool) or version != AUDIO_ASSET_TRACK_MANIFEST_VERSION:
            raise ValueError("Unsupported meeting audio track manifest version.")
        if isinstance(track_manifest, (str, bytes, dict)):
            raise ValueError("Meeting audio track manifest must be a list of tracks.")
        tracks = list(track_manifest)
        if not tracks:
            raise ValueError("Meeting audio track manifest must not be empty.")
        required = {
            "source",
            "streamIndex",
            "codec",
            "sampleRate",
            "channels",
            "timelineOriginMs",
            "durationMs",
            "sampleCount",
            "pcmSha256",
            "equalityVerified",
        }
        normalized: builtins.list[dict[str, Any]] = []
        for item in tracks:
            if not isinstance(item, dict) or set(item) not in (required, required | {"inputSources"}):
                raise ValueError("Meeting audio track manifest fields are invalid.")
            source = str(item.get("source") or "").strip()
            track_codec = str(item.get("codec") or "").strip().lower()
            integers: dict[str, int] = {}
            for field in (
                "streamIndex",
                "sampleRate",
                "channels",
                "timelineOriginMs",
                "durationMs",
                "sampleCount",
            ):
                value = item.get(field)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"Meeting audio track {field} must be an integer.")
                integers[field] = value
            if source not in AUDIO_ASSET_TRACK_SOURCES:
                raise ValueError("Meeting audio track source is invalid.")
            if track_codec != asset_codec:
                raise ValueError("Meeting audio track codec does not match its asset.")
            if integers["streamIndex"] < 0:
                raise ValueError("Meeting audio track stream index is invalid.")
            if integers["sampleRate"] != asset_sample_rate or integers["sampleRate"] <= 0:
                raise ValueError("Meeting audio track sample rate does not match its asset.")
            if integers["channels"] != asset_channels or integers["channels"] <= 0:
                raise ValueError("Meeting audio track channels do not match its asset.")
            if integers["timelineOriginMs"] < 0:
                raise ValueError("Meeting audio track timeline origin is invalid.")
            if integers["durationMs"] <= 0:
                raise ValueError("Meeting audio track duration must be positive.")
            if integers["sampleCount"] <= 0:
                raise ValueError("Meeting audio track sample count must be positive.")
            pcm_sha256 = str(item.get("pcmSha256") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", pcm_sha256):
                raise ValueError("Meeting audio track PCM SHA-256 is invalid.")
            equality = item.get("equalityVerified")
            if not isinstance(equality, bool):
                raise ValueError("Meeting audio track equality verification must be boolean.")
            normalized.append(
                {
                    "source": source,
                    "streamIndex": integers["streamIndex"],
                    "codec": track_codec,
                    "sampleRate": integers["sampleRate"],
                    "channels": integers["channels"],
                    "timelineOriginMs": integers["timelineOriginMs"],
                    "durationMs": integers["durationMs"],
                    "sampleCount": integers["sampleCount"],
                    "pcmSha256": pcm_sha256,
                    "equalityVerified": equality,
                }
            )
            if "inputSources" in item:
                inputs = item["inputSources"]
                if track_codec != "opus" or not valid_mix_inputs(source, inputs):
                    raise ValueError("Invalid Meeting mix inputs.")
                normalized[-1]["inputSources"] = list(inputs)
        if [item["streamIndex"] for item in normalized] != list(range(len(normalized))):
            raise ValueError("Meeting audio track stream indexes must be ordered and contiguous.")
        if len({item["source"] for item in normalized}) != len(normalized):
            raise ValueError("Meeting audio track sources must be unique within an asset.")
        return normalized

    @staticmethod
    def _audio_asset_from_row(row: sqlite3.Row) -> dict[str, Any]:
        manifest = _loads(row["track_manifest_json"], [])
        if not isinstance(manifest, list):
            manifest = []
        return {
            "id": row["id"],
            "meetingId": row["meeting_id"],
            "kind": row["kind"],
            "relativePath": row["relative_path"],
            "codec": row["codec"],
            "sampleRate": row["sample_rate"],
            "channels": row["channels"],
            "durationMs": row["duration_ms"],
            "byteSize": row["byte_size"],
            "sha256": row["sha256"],
            "trackManifestVersion": row["track_manifest_version"],
            "trackManifest": manifest,
            "equalityVerified": bool(row["equality_verified"]),
            "createdAt": row["created_at"],
        }

    def _audio_assets_conn(self, conn: sqlite3.Connection, meeting_id: str) -> builtins.list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM meeting_audio_assets WHERE meeting_id=? ORDER BY created_at,kind", (meeting_id,)
        ).fetchall()
        return [self._audio_asset_from_row(row) for row in rows]

    def audio_assets(self, meeting_id: str) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        return self._audio_assets_conn(db._get_connection(), meeting_id)

    def ready_meetings_with_audio_mix(self) -> builtins.list[str]:
        rows = db._get_connection().execute(
            """SELECT m.id FROM meetings m WHERE m.state='ready' AND EXISTS (
                 SELECT 1 FROM meeting_audio_assets a WHERE a.meeting_id=m.id AND a.kind='playback_mix'
               ) ORDER BY m.id"""
        )
        return [row["id"] for row in rows]

    def has_unpurged_audio_chunks(self, meeting_id: str) -> bool:
        return (
            db._get_connection()
            .execute(
                """SELECT 1 FROM meeting_audio_chunks WHERE meeting_id=?
               AND state IN ('complete','prepared','purge_pending') LIMIT 1""",
                (meeting_id,),
            )
            .fetchone()
            is not None
        )

    def recorded_audio_checksums(self, meeting_id: str) -> dict[str, str]:
        rows = db._get_connection().execute(
            """SELECT relative_path,sha256 FROM meeting_audio_chunks WHERE meeting_id=?
               AND state IN ('complete','purge_pending','purged')""",
            (meeting_id,),
        )
        return {row["relative_path"]: row["sha256"] for row in rows}

    def required_microphone_sources(self, meeting_id: str) -> frozenset[str]:
        """Find intervals where only one of the recorded raw/clean tracks contains audio."""
        rows = db._get_connection().execute(
            """SELECT source,started_at_ms,ended_at_ms,0 AS gap FROM meeting_audio_chunks
               WHERE meeting_id=? AND source IN ('microphone','mic_clean')
                 AND state IN ('complete','purge_pending','purged')
               UNION ALL SELECT source,started_at_ms,ended_at_ms,1 AS gap FROM meeting_audio_gaps
               WHERE meeting_id=? AND source IN ('microphone','mic_clean')""",
            (meeting_id, meeting_id),
        )
        events: dict[int, list[tuple[str, bool, int]]] = {}
        recorded = set()
        for source, start, end, gap in rows:
            if end <= start:
                continue
            if not gap:
                recorded.add(source)
            events.setdefault(start, []).append((source, bool(gap), 1))
            events.setdefault(end, []).append((source, bool(gap), -1))
        if len(recorded) < 2:
            return frozenset()
        active = {(s, gap): 0 for s in recorded for gap in (False, True)}
        required: set[str] = set()
        for instant in sorted(events):
            for source, gap, delta in events[instant]:
                active[source, gap] += delta
            has_raw = active["microphone", False] > 0 and not active["microphone", True]
            has_clean = active["mic_clean", False] > 0 and not active["mic_clean", True]
            if has_raw != has_clean:
                required.add("microphone" if has_raw else "mic_clean")
        return frozenset(required)

    def commit_compact_audio(
        self,
        meeting_id: str,
        verified_mix: dict[str, Any],
        remove_files: Callable[[builtins.list[dict[str, Any]], dict[str, int]], None],
    ) -> bool:
        """Serialize retirement with state transitions and publish tombstones only after unlink."""
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            ready = conn.execute(
                """SELECT 1 FROM meetings m JOIN canonical_transcript_heads h ON h.transcript_id=m.id
                   WHERE m.id=? AND m.state='ready'""",
                (meeting_id,),
            ).fetchone()
            assets = self._audio_assets_conn(conn, meeting_id)
            if not ready or [a for a in assets if a["kind"] == "playback_mix"] != [verified_mix]:
                return False
            chunks = conn.execute(
                """SELECT source, MAX(ended_at_ms) AS end_ms, MAX(state='prepared') AS prepared
                   FROM meeting_audio_chunks WHERE meeting_id=? GROUP BY source""",
                (meeting_id,),
            ).fetchall()
            if any(row["prepared"] for row in chunks):
                return False
            remove_files(assets, {row["source"]: row["end_ms"] for row in chunks})
            conn.execute(
                """DELETE FROM meeting_audio_assets WHERE meeting_id=?
                   AND kind IN ('multitrack_flac','playback_microphone','playback_system')""",
                (meeting_id,),
            )
            conn.execute(
                """UPDATE meeting_audio_chunks SET state='purged' WHERE meeting_id=?
                   AND state IN ('complete','purge_pending')""",
                (meeting_id,),
            )
            return True

    def expired_audio_meetings(self, *, now: datetime | None = None) -> builtins.list[str]:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        rows = (
            db._get_connection()
            .execute(
                """SELECT id,ended_at,audio_retention_days FROM meetings
               WHERE audio_retention_days>0 AND ended_at IS NOT NULL
                 AND state NOT IN ('starting','recording','paused','stopping','finalizing','analyzing')
                 AND EXISTS(SELECT 1 FROM meeting_audio_chunks c WHERE c.meeting_id=meetings.id)"""
            )
            .fetchall()
        )
        expired = []
        for row in rows:
            try:
                ended = datetime.fromisoformat(str(row["ended_at"]).replace("Z", "+00:00"))
            except ValueError:
                continue
            if current >= ended.astimezone(UTC) + timedelta(days=int(row["audio_retention_days"])):
                expired.append(str(row["id"]))
        return expired

    def mark_audio_purged(self, meeting_id: str, *, purged_at: str) -> None:
        current = self.get(meeting_id)
        metadata = dict(current.get("captureMetadata", {}))
        metadata["audioPurgedAt"] = purged_at
        with db._get_connection() as conn:
            conn.execute("DELETE FROM meeting_audio_chunks WHERE meeting_id=?", (meeting_id,))
            conn.execute("DELETE FROM meeting_audio_assets WHERE meeting_id=?", (meeting_id,))
            conn.execute(
                "UPDATE meetings SET capture_metadata_json=?,updated_at=? WHERE id=?",
                (_json(metadata), purged_at, meeting_id),
            )
            conn.commit()

    def next_audio_chunk_sequence(self, meeting_id: str, source: str) -> int:
        row = (
            db._get_connection()
            .execute(
                "SELECT COALESCE(MAX(sequence), -1) + 1 FROM meeting_audio_chunks WHERE meeting_id = ? AND source = ?",
                (meeting_id, source),
            )
            .fetchone()
        )
        return int(row[0])

    def next_audio_offset_ms(self, meeting_id: str, source: str) -> int:
        conn = db._get_connection()
        chunk_end = int(
            conn.execute(
                """SELECT COALESCE(MAX(ended_at_ms), 0) FROM meeting_audio_chunks
               WHERE meeting_id = ? AND source = ? AND state='complete'""",
                (meeting_id, source),
            ).fetchone()[0]
        )
        gap_end = int(
            conn.execute(
                "SELECT COALESCE(MAX(ended_at_ms), 0) FROM meeting_audio_gaps WHERE meeting_id = ? AND source IN (?, 'all')",
                (meeting_id, source),
            ).fetchone()[0]
        )
        return max(chunk_end, gap_end)

    def add_audio_gap(
        self,
        meeting_id: str,
        *,
        source: str,
        started_at_ms: int,
        ended_at_ms: int,
        reason: str,
    ) -> dict[str, Any]:
        self.get(meeting_id)
        if source not in {"microphone", "system", "mic_clean", "all"}:
            raise ValueError("Invalid meeting gap source.")
        gap_id = uuid4().hex
        now = _utc_now()
        start = max(0, int(started_at_ms))
        end = max(start, int(ended_at_ms))
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO meeting_audio_gaps(id,meeting_id,source,started_at_ms,ended_at_ms,reason,created_at) VALUES (?,?,?,?,?,?,?)",
                (gap_id, meeting_id, source, start, end, reason[:80], now),
            )
            conn.commit()
        return {
            "id": gap_id,
            "meetingId": meeting_id,
            "source": source,
            "startedAtMs": start,
            "endedAtMs": end,
            "reason": reason[:80],
            "createdAt": now,
        }

    def _audio_gaps_conn(self, conn: sqlite3.Connection, meeting_id: str) -> builtins.list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM meeting_audio_gaps WHERE meeting_id = ? ORDER BY started_at_ms, id", (meeting_id,)
        ).fetchall()
        return [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "source": row["source"],
                "startedAtMs": row["started_at_ms"],
                "endedAtMs": row["ended_at_ms"],
                "reason": row["reason"],
                "createdAt": row["created_at"],
            }
            for row in rows
        ]

    def audio_gaps(self, meeting_id: str) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        return self._audio_gaps_conn(db._get_connection(), meeting_id)

    def audio_chunks(self, meeting_id: str, source: str | None = None) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        params: tuple[Any, ...] = (meeting_id,)
        where = "meeting_id = ? AND state = 'complete'"
        if source:
            where += " AND source = ?"
            params = (meeting_id, source)
        rows = (
            db._get_connection()
            .execute(f"SELECT * FROM meeting_audio_chunks WHERE {where} ORDER BY source, sequence", params)
            .fetchall()
        )
        return [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "source": row["source"],
                "sequence": row["sequence"],
                "relativePath": row["relative_path"],
                "startedAtMs": row["started_at_ms"],
                "endedAtMs": row["ended_at_ms"],
                "state": row["state"],
                "sha256": row["sha256"],
                "createdAt": row["created_at"],
            }
            for row in rows
        ]

    def quarantine_audio_chunk(self, meeting_id: str, chunk_id: str, *, reason: str) -> None:
        self.get(meeting_id)
        with db._get_connection() as conn:
            row = conn.execute(
                "SELECT source,started_at_ms,ended_at_ms FROM meeting_audio_chunks WHERE meeting_id=? AND id=?",
                (meeting_id, chunk_id),
            ).fetchone()
            if row is None:
                return
            conn.execute(
                "UPDATE meeting_audio_chunks SET state='quarantined' WHERE meeting_id=? AND id=?",
                (meeting_id, chunk_id),
            )
            conn.execute(
                """INSERT INTO meeting_audio_gaps
                   (id,meeting_id,source,started_at_ms,ended_at_ms,reason,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (
                    uuid4().hex,
                    meeting_id,
                    row["source"],
                    row["started_at_ms"],
                    row["ended_at_ms"],
                    str(reason)[:120],
                    _utc_now(),
                ),
            )
            conn.commit()

    def save_output(
        self,
        meeting_id: str,
        *,
        kind: str,
        payload: dict[str, Any],
        schema_version: str = "1",
        status: str = "completed",
        error_message: str = "",
        transcript_revision: str = "canonical",
        provider: str = "",
    ) -> dict[str, Any]:
        meeting = self.get(meeting_id)
        transcript_edit_version = int(meeting.get("transcriptEditVersion", 0))
        now = _utc_now()
        output_id = uuid4().hex
        version = 1
        supersedes_id: str | None = None
        conn = db._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM meeting_outputs WHERE meeting_id=? AND kind=? AND schema_version=?",
                (meeting_id, kind, schema_version),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO meeting_outputs
                       (id,meeting_id,kind,schema_version,status,payload_json,error_message,
                        version,supersedes_id,transcript_revision,transcript_edit_version,
                        provider,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        output_id,
                        meeting_id,
                        kind,
                        schema_version,
                        status,
                        _json(payload),
                        error_message,
                        version,
                        None,
                        transcript_revision,
                        transcript_edit_version,
                        provider,
                        now,
                        now,
                    ),
                )
            else:
                supersedes_id = uuid4().hex
                conn.execute(
                    """INSERT INTO meeting_output_versions
                       (id,meeting_id,kind,schema_version,version,supersedes_id,
                        transcript_revision,transcript_edit_version,provider,status,
                        payload_json,error_message,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        supersedes_id,
                        meeting_id,
                        kind,
                        schema_version,
                        existing["version"],
                        existing["supersedes_id"],
                        existing["transcript_revision"],
                        existing["transcript_edit_version"],
                        existing["provider"],
                        existing["status"],
                        existing["payload_json"],
                        existing["error_message"],
                        existing["updated_at"],
                    ),
                )
                output_id = str(existing["id"])
                version = int(existing["version"]) + 1
                conn.execute(
                    """UPDATE meeting_outputs SET status=?,payload_json=?,error_message=?,
                       version=?,supersedes_id=?,transcript_revision=?,transcript_edit_version=?,
                       provider=?,updated_at=? WHERE id=?""",
                    (
                        status,
                        _json(payload),
                        error_message,
                        version,
                        supersedes_id,
                        transcript_revision,
                        transcript_edit_version,
                        provider,
                        now,
                        output_id,
                    ),
                )
            if kind == "analysis" and status == "completed":
                self._sync_action_items_conn(conn, meeting_id, payload.get("actionItems", []), now=now)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {
            "id": output_id,
            "meetingId": meeting_id,
            "kind": kind,
            "schemaVersion": schema_version,
            "status": status,
            "payload": payload,
            "version": version,
            "supersedesId": supersedes_id,
            "transcriptRevision": transcript_revision,
            "transcriptEditVersion": transcript_edit_version,
            "provider": provider,
            "errorMessage": error_message,
            "createdAt": now,
            "updatedAt": now,
        }

    def get_analysis_chunk(
        self,
        meeting_id: str,
        *,
        stage: str,
        input_sha256: str,
        model: str,
        schema_version: str,
    ) -> dict[str, Any] | None:
        if stage not in {"single", "map", "reduce"}:
            raise ValueError("Invalid meeting analysis cache stage.")
        if not re.fullmatch(r"[0-9a-f]{64}", str(input_sha256)):
            raise ValueError("Meeting analysis cache digest is invalid.")
        row = (
            db._get_connection()
            .execute(
                """SELECT payload_json FROM meeting_analysis_chunks
               WHERE meeting_id=? AND stage=? AND input_sha256=? AND model=?
                 AND schema_version=?""",
                (meeting_id, stage, input_sha256, str(model or ""), str(schema_version)),
            )
            .fetchone()
        )
        payload = _loads(row["payload_json"], None) if row is not None else None
        return payload if isinstance(payload, dict) else None

    def put_analysis_chunk(
        self,
        meeting_id: str,
        *,
        stage: str,
        input_sha256: str,
        model: str,
        schema_version: str,
        payload: dict[str, Any],
    ) -> None:
        self.get(meeting_id)
        if stage not in {"single", "map", "reduce"}:
            raise ValueError("Invalid meeting analysis cache stage.")
        if not re.fullmatch(r"[0-9a-f]{64}", str(input_sha256)):
            raise ValueError("Meeting analysis cache digest is invalid.")
        if not isinstance(payload, dict):
            raise ValueError("Meeting analysis cache payload must be an object.")
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute(
                """INSERT INTO meeting_analysis_chunks
                   (meeting_id,stage,input_sha256,model,schema_version,payload_json,
                    created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(meeting_id,stage,input_sha256,model,schema_version)
                   DO UPDATE SET payload_json=excluded.payload_json,
                                 updated_at=excluded.updated_at""",
                (
                    meeting_id,
                    stage,
                    input_sha256,
                    str(model or ""),
                    str(schema_version),
                    _json(payload),
                    now,
                    now,
                ),
            )
            # Re-analysis after transcript edits may create new digests. Keep a
            # generous bounded cache so five-hour retries remain resumable
            # without allowing one meeting to grow the database indefinitely.
            conn.execute(
                """DELETE FROM meeting_analysis_chunks
                   WHERE meeting_id=? AND rowid NOT IN (
                     SELECT rowid FROM meeting_analysis_chunks
                     WHERE meeting_id=? ORDER BY updated_at DESC LIMIT 256
                   )""",
                (meeting_id, meeting_id),
            )
            conn.commit()

    def _sync_action_items_conn(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        items: Any,
        *,
        now: str,
    ) -> None:
        if not isinstance(items, list):
            items = []
        speaker_rows = conn.execute(
            "SELECT id,label,display_name FROM meeting_speakers WHERE meeting_id=?",
            (meeting_id,),
        ).fetchall()
        speaker_names: dict[str, set[str]] = {}
        for speaker in speaker_rows:
            for candidate in (speaker["label"], speaker["display_name"]):
                key = _action_semantic_key(candidate)
                if key:
                    speaker_names.setdefault(key, set()).add(str(speaker["id"]))

        def linked_speaker_id(owner: Any) -> str | None:
            key = _action_semantic_key(owner)
            matches = speaker_names.get(key, set())
            return next(iter(matches)) if len(matches) == 1 else None

        normalized: builtins.list[dict[str, Any]] = []
        seen_payloads: dict[tuple[str, str, str], dict[str, Any]] = {}
        for raw in items:
            if not isinstance(raw, dict):
                continue
            item_id = str(raw.get("id") or "").strip()[:96]
            text = str(raw.get("text") or "").strip()
            status = str(raw.get("status") or "open")
            if not item_id or not text or status not in {"open", "done", "dismissed"}:
                continue
            segment_ids = _action_segment_ids(raw.get("segmentIds"))
            semantic_key = _action_semantic_key(text)
            duplicate_key = (
                semantic_key,
                str(raw.get("owner") or "").strip().casefold(),
                str(raw.get("dueDate") or "").strip(),
            )
            duplicate = seen_payloads.get(duplicate_key)
            if duplicate is not None:
                duplicate["segmentIds"] = list(dict.fromkeys([*duplicate["segmentIds"], *segment_ids]))
                continue
            item = {
                "id": item_id,
                "text": text,
                "owner": raw.get("owner"),
                "ownerSpeakerId": linked_speaker_id(raw.get("owner")),
                "dueDate": raw.get("dueDate"),
                "status": status,
                "segmentIds": segment_ids,
            }
            normalized.append(item)
            seen_payloads[duplicate_key] = item

        existing_rows = conn.execute(
            "SELECT * FROM meeting_action_items WHERE meeting_id=? ORDER BY created_at,id",
            (meeting_id,),
        ).fetchall()
        existing_user_items = [
            {
                "id": str(row["id"]),
                "text": str(row["text"]),
                "segmentIds": _action_segment_ids(_loads(row["segment_ids_json"], [])),
            }
            for row in existing_rows
            if bool(row["user_modified"])
        ]
        user_ids = {str(item["id"]) for item in existing_user_items}
        matched_user_ids: set[str] = set()
        automatic_items: builtins.list[dict[str, Any]] = []
        automatic_ids: set[str] = set()

        # A user-edited row is intentionally carried across generations even if
        # the new model response omits it. Unedited automatic rows are exactly
        # the current analysis projection and must not survive when absent.
        conn.execute(
            """UPDATE meeting_action_items SET provenance='carried_user',updated_at=?
               WHERE meeting_id=? AND user_modified=1""",
            (now, meeting_id),
        )

        for incoming in normalized:
            candidates = [
                (score, str(existing["id"]), existing)
                for existing in existing_user_items
                if str(existing["id"]) not in matched_user_ids
                if (score := _action_user_match_score(incoming, existing)) is not None
            ]
            if candidates:
                _score, matched_id, existing = max(candidates, key=lambda value: (value[0], value[1]))
                matched_user_ids.add(matched_id)
                merged_citations = list(dict.fromkeys([*existing["segmentIds"], *incoming["segmentIds"]]))
                conn.execute(
                    """UPDATE meeting_action_items
                       SET segment_ids_json=?,provenance='carried_user',updated_at=?
                       WHERE meeting_id=? AND id=? AND user_modified=1""",
                    (_json(merged_citations), now, meeting_id, matched_id),
                )
                # If this semantic action previously also existed as an
                # automatic row under the new content ID, leaving it out of
                # automatic_ids removes that duplicate below.
                continue

            effective_id = str(incoming["id"])
            if effective_id in user_ids or effective_id in automatic_ids:
                salt = 0
                while True:
                    candidate = _action_collision_id(
                        effective_id,
                        str(incoming["text"]),
                        incoming["segmentIds"],
                        salt=salt,
                    )
                    if candidate not in user_ids and candidate not in automatic_ids:
                        effective_id = candidate
                        break
                    salt += 1
            projected = dict(incoming)
            projected["id"] = effective_id
            automatic_items.append(projected)
            automatic_ids.add(effective_id)

        if automatic_ids:
            placeholders = ",".join("?" for _ in automatic_ids)
            conn.execute(
                f"""DELETE FROM meeting_action_items
                    WHERE meeting_id=? AND user_modified=0 AND id NOT IN ({placeholders})""",
                (meeting_id, *sorted(automatic_ids)),
            )
        else:
            conn.execute(
                "DELETE FROM meeting_action_items WHERE meeting_id=? AND user_modified=0",
                (meeting_id,),
            )
        for item in automatic_items:
            conn.execute(
                """INSERT INTO meeting_action_items
                   (id,meeting_id,text,owner,owner_speaker_id,due_date,status,segment_ids_json,user_modified,
                    provenance,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(meeting_id,id) DO UPDATE SET
                   text=excluded.text,owner=excluded.owner,owner_speaker_id=excluded.owner_speaker_id,
                   due_date=excluded.due_date,
                   status=excluded.status,segment_ids_json=excluded.segment_ids_json,
                   provenance='automatic',updated_at=excluded.updated_at
                   WHERE meeting_action_items.meeting_id=excluded.meeting_id
                     AND meeting_action_items.user_modified=0""",
                (
                    item["id"],
                    meeting_id,
                    item["text"],
                    item["owner"],
                    item["ownerSpeakerId"],
                    item["dueDate"],
                    item["status"],
                    _json(item["segmentIds"]),
                    0,
                    "automatic",
                    now,
                    now,
                ),
            )

    def update_action_item(self, meeting_id: str, item_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        self.get(meeting_id)
        row = (
            db._get_connection()
            .execute(
                "SELECT * FROM meeting_action_items WHERE meeting_id = ? AND id = ?",
                (meeting_id, item_id),
            )
            .fetchone()
        )
        if row is None:
            raise MeetingNotFound("Meeting action item not found")
        text = str(changes.get("text", row["text"])).strip()
        owner = changes.get("owner", row["owner"])
        owner_speaker_id = row["owner_speaker_id"]
        due_date = changes.get("dueDate", row["due_date"])
        status = str(changes.get("status", row["status"]))
        if not text or len(text) > 4000:
            raise ValueError("Action item text must contain 1 to 4000 characters.")
        if status not in {"open", "done", "dismissed"}:
            raise ValueError("Invalid action item status.")
        owner = None if owner is None or not str(owner).strip() else str(owner).strip()[:200]
        due_date = None if due_date is None or not str(due_date).strip() else str(due_date).strip()[:40]
        now = _utc_now()
        with db._get_connection() as conn:
            if "owner" in changes:
                owner_speaker_id = None
                if owner:
                    owner_key = _action_semantic_key(owner)
                    candidates = conn.execute(
                        "SELECT id,label,display_name FROM meeting_speakers WHERE meeting_id=?",
                        (meeting_id,),
                    ).fetchall()
                    matches = {
                        str(candidate["id"])
                        for candidate in candidates
                        if owner_key
                        in {
                            _action_semantic_key(candidate["label"]),
                            _action_semantic_key(candidate["display_name"]),
                        }
                    }
                    if len(matches) == 1:
                        owner_speaker_id = next(iter(matches))
            conn.execute(
                """UPDATE meeting_action_items SET text=?,owner=?,owner_speaker_id=?,due_date=?,status=?,
                   user_modified=1,provenance='user_modified',updated_at=?
                   WHERE meeting_id=? AND id=?""",
                (text, owner, owner_speaker_id, due_date, status, now, meeting_id, item_id),
            )
            conn.commit()
        return self.action_items(meeting_id, item_id=item_id)[0]

    def _action_items_conn(
        self,
        conn: sqlite3.Connection,
        meeting_id: str,
        *,
        item_id: str | None = None,
    ) -> builtins.list[dict[str, Any]]:
        where = "a.meeting_id = ?" + (" AND a.id = ?" if item_id else "")
        params = (meeting_id, item_id) if item_id else (meeting_id,)
        rows = conn.execute(
            f"""SELECT a.*,s.display_name AS linked_owner_name
                FROM meeting_action_items a
                LEFT JOIN meeting_speakers s
                  ON s.meeting_id=a.meeting_id AND s.id=a.owner_speaker_id
                WHERE {where} ORDER BY a.created_at, a.id""",
            params,
        ).fetchall()
        return [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "text": row["text"],
                "owner": row["linked_owner_name"] or row["owner"],
                "ownerSpeakerId": row["owner_speaker_id"],
                "dueDate": row["due_date"],
                "status": row["status"],
                "segmentIds": _loads(row["segment_ids_json"], []),
                "userModified": bool(row["user_modified"]),
                "provenance": str(row["provenance"] or "automatic"),
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows
        ]

    def action_items(self, meeting_id: str, *, item_id: str | None = None) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        return self._action_items_conn(db._get_connection(), meeting_id, item_id=item_id)

    def rename_speaker(self, meeting_id: str, speaker_id: str, display_name: str) -> int:
        self.get(meeting_id)
        display_name = display_name.strip()
        if not display_name or len(display_name) > 120:
            raise ValueError("Speaker name must contain 1 to 120 characters.")
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT s.profile_id,s.display_name,s.display_name_source,
                          s.participant_address,p.display_name AS profile_display_name,
                          p.is_named AS profile_is_named
                   FROM meeting_speakers s
                   LEFT JOIN speaker_profiles p ON p.id=s.profile_id
                   WHERE s.meeting_id=? AND s.id=?""",
                (meeting_id, speaker_id),
            ).fetchone()
            if current is None:
                conn.rollback()
                return 0
            speaker_update = conn.execute(
                """UPDATE meeting_speakers SET display_name = ?, display_name_source='manual',
                   participant_name='',participant_address='',participant_link_source='',
                   updated_at = ? WHERE meeting_id = ? AND id = ?""",
                (display_name, now, meeting_id, speaker_id),
            )
            segment_update = conn.execute(
                "UPDATE meeting_segments SET speaker_label = ? WHERE meeting_id = ? AND speaker_id = ?",
                (display_name, meeting_id, speaker_id),
            )
            if current["profile_id"] and self._speaker_library_enabled_conn(conn):
                # Merely re-submitting an automatically generated placeholder
                # must not turn it into a trusted/named Voice Library entry.
                is_meaningful_name = not _is_generated_speaker_profile_name(str(current["profile_id"]), display_name)
                conn.execute(
                    """UPDATE speaker_profiles SET display_name=?,
                       is_named=CASE WHEN ? THEN 1 ELSE is_named END,updated_at=?
                       WHERE id=?""",
                    (
                        display_name,
                        1 if is_meaningful_name else 0,
                        now,
                        current["profile_id"],
                    ),
                )
            conn.commit()
        return max(int(speaker_update.rowcount), int(segment_update.rowcount))

    def assign_speaker_participant(
        self,
        meeting_id: str,
        speaker_id: str,
        participant: dict[str, Any] | None,
        *,
        source: str = "manual",
    ) -> dict[str, Any]:
        """Persist only an explicitly confirmed Outlook participant link."""
        self.get(meeting_id)
        if source not in {"manual", "voice_profile", "account", "llm"}:
            raise ValueError("Invalid participant assignment source.")
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                """SELECT * FROM meeting_speakers
                   WHERE meeting_id=? AND id=?""",
                (meeting_id, speaker_id),
            ).fetchone()
            if current is None:
                raise MeetingNotFound("Meeting speaker not found")

            if participant is None:
                profile = (
                    conn.execute(
                        "SELECT display_name,is_named FROM speaker_profiles WHERE id=?",
                        (current["profile_id"],),
                    ).fetchone()
                    if current["profile_id"]
                    else None
                )
                if profile is not None and bool(profile["is_named"]):
                    display_name = str(profile["display_name"])
                    display_source = "profile"
                else:
                    display_name = str(current["label"] or "")
                    display_source = "anonymous"
                participant_name = ""
                participant_address = ""
                link_source = ""
            else:
                participant_address = str(participant.get("address") or "").strip().lower()
                participant_name = str(participant.get("name") or participant_address).strip()[:200]
                if (
                    len(participant_name) > 200
                    or len(participant_address) > 320
                    or not re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", participant_address)
                ):
                    raise ValueError("The selected Outlook participant is invalid.")
                display_name = participant_name
                display_source = "manual"
                link_source = source

            conn.execute(
                """UPDATE meeting_speakers SET display_name=?,display_name_source=?,
                   participant_name=?,participant_address=?,participant_link_source=?,
                   updated_at=? WHERE meeting_id=? AND id=?""",
                (
                    display_name,
                    display_source,
                    participant_name,
                    participant_address,
                    link_source,
                    now,
                    meeting_id,
                    speaker_id,
                ),
            )
            conn.execute(
                "UPDATE meeting_segments SET speaker_label=? WHERE meeting_id=? AND speaker_id=?",
                (display_name, meeting_id, speaker_id),
            )
            conn.commit()
        return {
            "speakerId": speaker_id,
            "displayName": display_name,
            "confirmedAttendee": (
                {"name": participant_name, "address": participant_address} if participant_address else None
            ),
            "source": link_source,
            "confirmedAt": now,
        }

    def assign_speaker_display_name(
        self,
        meeting_id: str,
        speaker_id: str,
        display_name: str,
    ) -> dict[str, Any]:
        """Persist a meeting-local speaker name without creating an identity link.

        A free name may describe a person, team, room, or shared microphone. It
        deliberately does not rename a linked biometric Voice Library profile
        and does not create an Outlook participant or email-recipient link.
        """
        self.get(meeting_id)
        display_name = " ".join(str(display_name).split())
        if not display_name or len(display_name) > 120:
            raise ValueError("Speaker name must contain 1 to 120 characters.")
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT id FROM meeting_speakers WHERE meeting_id=? AND id=?",
                (meeting_id, speaker_id),
            ).fetchone()
            if current is None:
                raise MeetingNotFound("Meeting speaker not found")
            conn.execute(
                """UPDATE meeting_speakers SET display_name=?,display_name_source='manual',
                   participant_name='',participant_address='',participant_link_source='custom_name',
                   updated_at=? WHERE meeting_id=? AND id=?""",
                (display_name, now, meeting_id, speaker_id),
            )
            conn.execute(
                "UPDATE meeting_segments SET speaker_label=? WHERE meeting_id=? AND speaker_id=?",
                (display_name, meeting_id, speaker_id),
            )
            conn.commit()
        return {
            "speakerId": speaker_id,
            "displayName": display_name,
            "confirmedAttendee": None,
            "customDisplayName": display_name,
            "source": "custom_name",
            "confirmedAt": now,
        }

    def create_chat_thread(self, meeting_id: str, title: str = "") -> dict[str, Any]:
        self.get(meeting_id)
        now = _utc_now()
        thread_id = uuid4().hex
        with db._get_connection() as conn:
            conn.execute(
                "INSERT INTO meeting_chat_threads(id,meeting_id,title,created_at,updated_at) VALUES (?,?,?,?,?)",
                (thread_id, meeting_id, title.strip()[:160], now, now),
            )
            conn.commit()
        return {
            "id": thread_id,
            "meetingId": meeting_id,
            "title": title.strip()[:160],
            "createdAt": now,
            "updatedAt": now,
        }

    def add_chat_message(
        self,
        thread_id: str,
        *,
        role: str,
        content: str,
        citations: builtins.list[str] | None = None,
    ) -> dict[str, Any]:
        if role not in {"user", "assistant", "system"}:
            raise ValueError("Invalid meeting chat role.")
        content = content.strip()
        if not content:
            raise ValueError("Meeting chat message cannot be empty.")
        conn = db._get_connection()
        thread = conn.execute("SELECT meeting_id FROM meeting_chat_threads WHERE id = ?", (thread_id,)).fetchone()
        if thread is None:
            raise MeetingNotFound("Meeting chat thread not found")
        now = _utc_now()
        message_id = uuid4().hex
        normalized_citations = list(dict.fromkeys(str(value) for value in (citations or []) if str(value)))
        with conn:
            conn.execute(
                "INSERT INTO meeting_chat_messages(id,thread_id,role,content,citations_json,created_at) VALUES (?,?,?,?,?,?)",
                (message_id, thread_id, role, content, _json(normalized_citations), now),
            )
            conn.execute("UPDATE meeting_chat_threads SET updated_at = ? WHERE id = ?", (now, thread_id))
        return {
            "id": message_id,
            "threadId": thread_id,
            "role": role,
            "content": content,
            "citations": normalized_citations,
            "createdAt": now,
        }

    def chat_threads(self, meeting_id: str) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        conn = db._get_connection()
        rows = conn.execute(
            "SELECT * FROM meeting_chat_threads WHERE meeting_id = ? ORDER BY updated_at DESC", (meeting_id,)
        ).fetchall()
        result = []
        for row in rows:
            messages = conn.execute(
                "SELECT * FROM meeting_chat_messages WHERE thread_id = ? ORDER BY created_at, id", (row["id"],)
            ).fetchall()
            result.append(
                {
                    "id": row["id"],
                    "meetingId": meeting_id,
                    "title": row["title"],
                    "createdAt": row["created_at"],
                    "updatedAt": row["updated_at"],
                    "messages": [
                        {
                            "id": message["id"],
                            "threadId": row["id"],
                            "role": message["role"],
                            "content": message["content"],
                            "citations": _loads(message["citations_json"], []),
                            "createdAt": message["created_at"],
                        }
                        for message in messages
                    ],
                }
            )
        return result

    @staticmethod
    def _speaker_library_enabled_conn(conn: sqlite3.Connection) -> bool:
        row = conn.execute("SELECT enabled FROM speaker_library_state WHERE id=1").fetchone()
        return bool(row is not None and row["enabled"])

    def speaker_library_enabled(self) -> bool:
        return self._speaker_library_enabled_conn(db._get_connection())

    def set_speaker_library_enabled(self, enabled: bool) -> None:
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """INSERT INTO speaker_library_state(id,enabled,updated_at)
                   VALUES (1,?,?)
                   ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,
                     updated_at=excluded.updated_at""",
                (1 if enabled else 0, now),
            )
            conn.commit()

    def speaker_profiles(self) -> builtins.list[dict[str, Any]]:
        rows = (
            db._get_connection()
            .execute(
                """SELECT id,display_name,is_named,sample_count,enrollment_sample_count,
                      enrolled_at,created_at,updated_at
               FROM speaker_profiles ORDER BY display_name"""
            )
            .fetchall()
        )
        return [
            {
                "id": row["id"],
                "displayName": row["display_name"],
                "sampleCount": row["sample_count"],
                "isNamed": bool(row["is_named"]),
                "enrolled": bool(row["enrollment_sample_count"]),
                "enrollmentSampleCount": int(row["enrollment_sample_count"] or 0),
                "enrolledAt": row["enrolled_at"] or "",
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows
        ]

    @staticmethod
    def _validate_speaker_profile_preview(audio: bytes, duration_ms: int, source: str) -> tuple[bytes, int, str]:
        payload = bytes(audio or b"")
        normalized_source = str(source or "").strip().lower()
        if normalized_source not in VOICE_PROFILE_PREVIEW_SOURCES:
            raise ValueError("Speaker reference source is invalid.")
        if len(payload) < 44 or len(payload) > VOICE_PROFILE_PREVIEW_MAX_BYTES:
            raise ValueError("Speaker reference audio has an invalid size.")
        try:
            with wave.open(io.BytesIO(payload), "rb") as reader:
                if (
                    reader.getnchannels() != 1
                    or reader.getsampwidth() != 2
                    or reader.getframerate() != 16_000
                    or reader.getcomptype() != "NONE"
                ):
                    raise ValueError("Speaker reference audio must be mono 16 kHz PCM16 WAV.")
                actual_duration_ms = round(reader.getnframes() * 1_000 / reader.getframerate())
        except (EOFError, wave.Error) as exc:
            raise ValueError("Speaker reference audio is not a valid WAV.") from exc
        declared_duration_ms = int(duration_ms)
        if not 2_000 <= actual_duration_ms <= 4_000 or abs(actual_duration_ms - declared_duration_ms) > 1:
            raise ValueError("Speaker reference audio duration is invalid.")
        return payload, actual_duration_ms, normalized_source

    @classmethod
    def _save_speaker_profile_preview_conn(
        cls,
        conn: sqlite3.Connection,
        profile_id: str,
        audio: bytes,
        *,
        duration_ms: int,
        source: str,
        replace: bool,
        now: str,
    ) -> bool:
        payload, actual_duration_ms, normalized_source = cls._validate_speaker_profile_preview(
            audio,
            duration_ms,
            source,
        )
        if conn.execute("SELECT 1 FROM speaker_profiles WHERE id=?", (profile_id,)).fetchone() is None:
            raise MeetingNotFound("Speaker profile not found")
        if replace:
            conn.execute(
                """INSERT INTO speaker_profile_previews
                   (profile_id,audio_blob,mime_type,duration_ms,source,created_at,updated_at)
                   VALUES (?,?,'audio/wav',?,?,?,?)
                   ON CONFLICT(profile_id) DO UPDATE SET
                     audio_blob=excluded.audio_blob,mime_type=excluded.mime_type,
                     duration_ms=excluded.duration_ms,source=excluded.source,
                     updated_at=excluded.updated_at""",
                (profile_id, payload, actual_duration_ms, normalized_source, now, now),
            )
            return True
        cursor = conn.execute(
            """INSERT OR IGNORE INTO speaker_profile_previews
               (profile_id,audio_blob,mime_type,duration_ms,source,created_at,updated_at)
               VALUES (?,?,'audio/wav',?,?,?,?)""",
            (profile_id, payload, actual_duration_ms, normalized_source, now, now),
        )
        return bool(cursor.rowcount)

    def save_speaker_profile_preview(
        self,
        profile_id: str,
        audio: bytes,
        *,
        duration_ms: int,
        source: str,
        replace: bool = False,
    ) -> bool:
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._speaker_library_enabled_conn(conn):
                raise VoiceLibraryDisabled("Voice Library is turned off.")
            saved = self._save_speaker_profile_preview_conn(
                conn,
                str(profile_id or "").strip(),
                audio,
                duration_ms=duration_ms,
                source=source,
                replace=replace,
                now=now,
            )
            conn.commit()
        return saved

    def speaker_profile_previews(self) -> dict[str, dict[str, Any]]:
        rows = (
            db._get_connection()
            .execute(
                """SELECT profile_id,duration_ms,source,created_at,updated_at
               FROM speaker_profile_previews"""
            )
            .fetchall()
        )
        return {
            str(row["profile_id"]): {
                "profileId": str(row["profile_id"]),
                "durationMs": int(row["duration_ms"]),
                "source": str(row["source"]),
                "createdAt": str(row["created_at"]),
                "updatedAt": str(row["updated_at"]),
            }
            for row in rows
        }

    def speaker_profile_preview(self, profile_id: str) -> dict[str, Any] | None:
        row = (
            db._get_connection()
            .execute(
                """SELECT audio_blob,mime_type,duration_ms,source,created_at,updated_at
               FROM speaker_profile_previews WHERE profile_id=?""",
                (str(profile_id or "").strip(),),
            )
            .fetchone()
        )
        if row is None:
            return None
        return {
            "audio": bytes(row["audio_blob"]),
            "mimeType": str(row["mime_type"]),
            "durationMs": int(row["duration_ms"]),
            "source": str(row["source"]),
            "createdAt": str(row["created_at"]),
            "updatedAt": str(row["updated_at"]),
        }

    def speaker_profile_preview_candidates(self) -> dict[str, dict[str, Any]]:
        """Return one private, retained-audio observation per learned profile.

        These descriptors are an internal capability-minting boundary.  They
        intentionally contain no filesystem path and must never be serialized
        directly to a REST response.  Explicit enrollment recordings are not
        persisted in older versions, so any profile with a retained Meeting
        observation can be lazily backfilled with a playback reference.
        """

        from src.meeting_audio_retention import retained_mix_source

        rows = (
            db._get_connection()
            .execute(
                """SELECT a.*,p.id AS profile_id,s.source,s.start_ms,s.end_ms,
                      COALESCE(o.quality,0.0) AS quality,o.created_at
               FROM speaker_profiles p
               JOIN speaker_profile_observations o ON o.profile_id=p.id
               JOIN meeting_segments s ON s.id=o.segment_id
                 AND s.meeting_id=o.meeting_id
               JOIN meetings m ON m.id=o.meeting_id
               JOIN meeting_audio_assets a ON a.meeting_id=o.meeting_id
                 AND (a.kind=CASE
                   WHEN s.source='microphone' THEN 'playback_microphone'
                   WHEN s.source='system' THEN 'playback_system'
                   ELSE '' END OR (a.kind='playback_mix' AND a.relative_path=o.meeting_id||'/final/playback.opus'))
               WHERE m.state IN ('ready','analysis_failed')
                 AND s.source IN ('microphone','system')
                 AND s.end_ms-s.start_ms>=2000
               ORDER BY p.id,quality DESC,(s.end_ms-s.start_ms) DESC,o.created_at DESC,a.kind='playback_mix'"""
            )
            .fetchall()
        )
        selected: dict[str, dict[str, Any]] = {}
        for row in rows:
            profile_id = str(row["profile_id"])
            if profile_id in selected:
                continue
            mix = None
            if row["kind"] == "playback_mix":
                mix = self._audio_asset_from_row(row)
                if retained_mix_source(mix) != row["source"] or int(row["end_ms"]) > mix["durationMs"]:
                    continue
                # The renderer constructs the fixed filename from the meeting ID.
                mix.pop("relativePath")
            segment_start_ms = max(0, int(row["start_ms"]))
            segment_end_ms = max(segment_start_ms, int(row["end_ms"]))
            segment_duration_ms = segment_end_ms - segment_start_ms
            duration_ms = min(4_000, segment_duration_ms)
            # Center long observations to avoid clipping a turn boundary while
            # preserving the original meeting-clock seek position.
            start_ms = segment_start_ms + max(0, (segment_duration_ms - duration_ms) // 2)
            selected[profile_id] = {
                "profileId": profile_id,
                "meetingId": str(row["meeting_id"]),
                "source": str(row["source"]),
                "startMs": start_ms,
                "endMs": start_ms + duration_ms,
                "durationMs": duration_ms,
            }
            if mix is not None:
                selected[profile_id]["mixAsset"] = mix
        return selected

    @staticmethod
    def _embedding_blob(values: builtins.list[float]) -> bytes:
        if len(values) != 256 or not all(math.isfinite(float(value)) for value in values):
            raise ValueError("Speaker embedding must contain 256 finite values.")
        return struct.pack("<256f", *(float(value) for value in values))

    @staticmethod
    def _embedding_values(blob: bytes | None) -> builtins.list[float] | None:
        if blob is None or len(blob) != 1024:
            return None
        return list(struct.unpack("<256f", blob))

    @staticmethod
    def _weighted_embedding_centroid(
        vectors: builtins.list[tuple[builtins.list[float], float]],
    ) -> builtins.list[float]:
        valid = [
            (vector, max(0.01, float(weight)))
            for vector, weight in vectors
            if len(vector) == 256
            and all(math.isfinite(float(value)) for value in vector)
            and math.isfinite(float(weight))
            and float(weight) > 0
        ]
        if not valid:
            raise ValueError("At least one finite speaker embedding is required.")
        total_weight = sum(weight for _vector, weight in valid)
        centroid = [sum(vector[index] * weight for vector, weight in valid) / total_weight for index in range(256)]
        norm = math.sqrt(sum(value * value for value in centroid))
        if not norm or not math.isfinite(norm):
            raise ValueError("Speaker embedding centroid is invalid.")
        return [value / norm for value in centroid]

    def _enrollment_sum_values(self, profile: sqlite3.Row) -> tuple[builtins.list[float] | None, int, float]:
        """Return the privacy-minimal weighted enrollment sum.

        Early development databases stored a normalized seed without an
        effective-weight marker. Treat that shape as ``count`` equal samples
        during migration so those local profiles remain usable.
        """

        count = max(0, int(profile["enrollment_sample_count"] or 0))
        values = self._embedding_values(profile["enrollment_embedding_blob"])
        if count <= 0 or values is None or not all(math.isfinite(value) for value in values):
            return None, count, 0.0
        weight_sum = float(profile["enrollment_weight_sum"] or 0.0)
        if not math.isfinite(weight_sum) or weight_sum <= 0:
            weight_sum = float(count)
        stored_norm = math.sqrt(sum(value * value for value in values))
        if not stored_norm or not math.isfinite(stored_norm):
            return None, count, weight_sum
        normalized = [value / stored_norm for value in values]
        resultant_norm = float(profile["enrollment_resultant_norm"] or 0.0)
        if not math.isfinite(resultant_norm) or resultant_norm <= 0:
            # Compatibility for the short development window that stored the
            # aggregate sum directly, and for the earlier normalized seed.
            resultant_norm = stored_norm if abs(stored_norm - 1.0) > 1e-4 else weight_sum
        return (
            [value * resultant_norm for value in normalized],
            count,
            weight_sum,
        )

    def _speaker_profile_vectors_conn(
        self,
        conn: sqlite3.Connection,
        profile_id: str,
        *,
        exclude_segment_ids: set[str] | None = None,
        exclude_meeting_id: str = "",
    ) -> tuple[builtins.list[tuple[builtins.list[float], float]], int]:
        profile = conn.execute(
            """SELECT enrollment_embedding_blob,enrollment_sample_count,
                      enrollment_weight_sum,enrollment_resultant_norm
               FROM speaker_profiles WHERE id=?""",
            (profile_id,),
        ).fetchone()
        if profile is None:
            return [], 0
        vectors: builtins.list[tuple[builtins.list[float], float]] = []
        enrollment_sum, enrollment_count, _weight_sum = self._enrollment_sum_values(profile)
        if enrollment_sum is not None:
            enrollment_norm = math.sqrt(sum(value * value for value in enrollment_sum))
            if enrollment_norm and math.isfinite(enrollment_norm):
                vectors.append(
                    (
                        [value / enrollment_norm for value in enrollment_sum],
                        enrollment_norm,
                    )
                )
        excluded = sorted(exclude_segment_ids or set())
        excluded_sql = (
            f" AND (segment_id IS NULL OR segment_id NOT IN ({','.join('?' for _ in excluded)}))" if excluded else ""
        )
        meeting_sql = " AND meeting_id<>?" if exclude_meeting_id else ""
        params: tuple[Any, ...] = (
            profile_id,
            *excluded,
            *((exclude_meeting_id,) if exclude_meeting_id else ()),
        )
        observations = conn.execute(
            f"""SELECT embedding_blob FROM speaker_profile_observations
                WHERE profile_id=? AND embedding_blob IS NOT NULL
                {excluded_sql}{meeting_sql}
                ORDER BY quality DESC,created_at DESC LIMIT 20""",
            params,
        ).fetchall()
        observation_count = int(
            conn.execute(
                f"""SELECT COUNT(*) FROM speaker_profile_observations
                    WHERE profile_id=?{excluded_sql}{meeting_sql}""",
                params,
            ).fetchone()[0]
        )
        for row in observations:
            vector = self._embedding_values(row["embedding_blob"])
            if vector is not None:
                vectors.append((vector, 1.0))
        return vectors, enrollment_count + observation_count

    def enroll_speaker_profile(
        self,
        display_name: str,
        embedding: builtins.list[float],
        *,
        quality: float = 1.0,
        profile_id: str = "",
        preview_audio: bytes | None = None,
        preview_duration_ms: int = 0,
        preview_source: str = "enrollment",
    ) -> dict[str, Any]:
        name = " ".join(str(display_name).split()).strip()
        if not name:
            raise ValueError("Speaker name is required.")
        if len(name) > 120:
            raise ValueError("Speaker name must be 120 characters or fewer.")
        self._embedding_blob(embedding)
        normalized_embedding = self._weighted_embedding_centroid([(embedding, 1.0)])
        bounded_quality = float(quality)
        if not math.isfinite(bounded_quality):
            raise ValueError("Speaker sample quality must be finite.")
        sample_weight = max(0.35, min(1.0, max(0.0, bounded_quality)))
        sample_sum = [value * sample_weight for value in normalized_embedding]
        now = _utc_now()
        resolved_id = str(profile_id or "").strip()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._speaker_library_enabled_conn(conn):
                raise VoiceLibraryDisabled("Voice Library is turned off.")
            if resolved_id:
                current = conn.execute(
                    """SELECT enrollment_embedding_blob,enrollment_sample_count,
                              enrollment_weight_sum,enrollment_resultant_norm
                       FROM speaker_profiles WHERE id=?""",
                    (resolved_id,),
                ).fetchone()
                if current is None:
                    raise MeetingNotFound("Speaker profile not found")
                current_sum, current_count, current_weight = self._enrollment_sum_values(current)
                enrollment_sum = list(sample_sum)
                if current_sum is not None:
                    enrollment_sum = [left + right for left, right in zip(current_sum, sample_sum, strict=True)]
                resultant_norm = math.sqrt(sum(value * value for value in enrollment_sum))
                if not resultant_norm or not math.isfinite(resultant_norm):
                    raise ValueError("Speaker enrollment centroid is invalid.")
                enrollment_centroid = [value / resultant_norm for value in enrollment_sum]
                conn.execute(
                    """UPDATE speaker_profiles SET display_name=?,is_named=1,
                       enrollment_embedding_blob=?,enrollment_sample_count=?,
                       enrollment_weight_sum=?,enrollment_resultant_norm=?,
                       enrolled_at=?,updated_at=? WHERE id=?""",
                    (
                        name,
                        self._embedding_blob(enrollment_centroid),
                        current_count + 1,
                        current_weight + sample_weight,
                        resultant_norm,
                        now,
                        now,
                        resolved_id,
                    ),
                )
            else:
                resolved_id = uuid4().hex
                conn.execute(
                    """INSERT INTO speaker_profiles
                       (id,display_name,embedding_json,embedding_blob,
                        enrollment_embedding_blob,enrollment_sample_count,
                        enrollment_weight_sum,enrollment_resultant_norm,
                        enrolled_at,is_named,sample_count,created_at,updated_at)
                       VALUES (?,?,?,NULL,?,1,?,?,?,1,0,?,?)""",
                    (
                        resolved_id,
                        name,
                        "[]",
                        self._embedding_blob(normalized_embedding),
                        sample_weight,
                        sample_weight,
                        now,
                        now,
                        now,
                    ),
                )
            self._recompute_speaker_profile_conn(conn, resolved_id, now)
            if preview_audio is not None:
                self._save_speaker_profile_preview_conn(
                    conn,
                    resolved_id,
                    preview_audio,
                    duration_ms=preview_duration_ms,
                    source=preview_source,
                    replace=True,
                    now=now,
                )
            row = conn.execute(
                """SELECT id,display_name,is_named,sample_count,enrollment_sample_count,
                          enrolled_at,created_at,updated_at
                   FROM speaker_profiles WHERE id=?""",
                (resolved_id,),
            ).fetchone()
            conn.commit()
        return {
            "id": row["id"],
            "displayName": row["display_name"],
            "sampleCount": int(row["sample_count"] or 0),
            "isNamed": bool(row["is_named"]),
            "enrolled": bool(row["enrollment_sample_count"]),
            "enrollmentSampleCount": int(row["enrollment_sample_count"] or 0),
            "enrolledAt": row["enrolled_at"] or "",
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
        }

    def register_speaker_embedding(
        self,
        meeting_id: str,
        speaker_id: str,
        segment_id: str,
        embedding: builtins.list[float],
        *,
        quality: float = 1.0,
    ) -> dict[str, Any]:
        self.get(meeting_id)
        self._embedding_blob(embedding)
        normalized_embedding = self._weighted_embedding_centroid([(embedding, 1.0)])
        blob = self._embedding_blob(normalized_embedding)
        bounded_quality = float(quality)
        if not math.isfinite(bounded_quality):
            raise ValueError("Speaker sample quality must be finite.")
        bounded_quality = max(0.0, min(1.0, bounded_quality))
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._speaker_library_enabled_conn(conn):
                return {
                    "profileId": "",
                    "similarity": 0.0,
                    "matched": False,
                    "autoNamed": False,
                    "skipped": "voice_library_disabled",
                }
            profiles = conn.execute(
                "SELECT id,display_name,is_named,embedding_blob,sample_count FROM speaker_profiles"
            ).fetchall()
            scores: builtins.list[tuple[float, sqlite3.Row]] = []
            for candidate in profiles:
                centroid = self._embedding_values(candidate["embedding_blob"])
                if centroid is not None:
                    scores.append(
                        (
                            sum(left * right for left, right in zip(normalized_embedding, centroid, strict=True)),
                            candidate,
                        )
                    )
            scores.sort(key=lambda item: item[0], reverse=True)
            best_score = scores[0][0] if scores else -1.0
            second_score = scores[1][0] if len(scores) > 1 else -1.0
            matched = bool(
                scores
                and best_score >= VOICE_PROFILE_MATCH_THRESHOLD
                and best_score - second_score >= VOICE_PROFILE_MATCH_MARGIN
            )
            profile_id = str(scores[0][1]["id"]) if matched else uuid4().hex
            if not matched:
                conn.execute(
                    """INSERT INTO speaker_profiles
                       (id,display_name,embedding_json,embedding_blob,is_named,sample_count,created_at,updated_at)
                       VALUES (?,?,?, ?,0,0,?,?)""",
                    (
                        profile_id,
                        _generated_speaker_profile_name(profile_id),
                        "[]",
                        blob,
                        now,
                        now,
                    ),
                )
                best_score = 1.0
            conn.execute(
                """INSERT OR REPLACE INTO speaker_profile_observations
                   (id,profile_id,meeting_id,segment_id,similarity,embedding_blob,quality,created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    hashlib.sha256(f"{profile_id}:{segment_id}".encode()).hexdigest()[:32],
                    profile_id,
                    meeting_id,
                    segment_id,
                    best_score,
                    blob,
                    bounded_quality,
                    now,
                ),
            )
            self._recompute_speaker_profile_conn(conn, profile_id, now)
            profile = conn.execute(
                "SELECT display_name,is_named,sample_count FROM speaker_profiles WHERE id=?", (profile_id,)
            ).fetchone()
            independent_matches = int(
                conn.execute(
                    """SELECT COUNT(DISTINCT o.segment_id) FROM speaker_profile_observations o
                   JOIN meeting_segments s ON s.id=o.segment_id
                   WHERE o.profile_id=? AND o.meeting_id=? AND s.speaker_id=?
                     AND o.similarity>=?""",
                    (
                        profile_id,
                        meeting_id,
                        speaker_id,
                        VOICE_PROFILE_MATCH_THRESHOLD,
                    ),
                ).fetchone()[0]
            )
            conn.execute(
                "UPDATE meeting_speakers SET profile_id=?,confidence=?,updated_at=? WHERE meeting_id=? AND id=?",
                (profile_id, best_score, now, meeting_id, speaker_id),
            )
            if bool(profile["is_named"]) and independent_matches >= 2 and matched:
                conn.execute(
                    """UPDATE meeting_speakers SET display_name=?,display_name_source='profile'
                       WHERE meeting_id=? AND id=? AND display_name_source<>'manual'""",
                    (profile["display_name"], meeting_id, speaker_id),
                )
                conn.execute(
                    """UPDATE meeting_segments SET speaker_label=? WHERE meeting_id=? AND speaker_id=?
                       AND EXISTS(SELECT 1 FROM meeting_speakers s WHERE s.id=?
                                  AND s.display_name_source='profile')""",
                    (profile["display_name"], meeting_id, speaker_id, speaker_id),
                )
            conn.commit()
        return {
            "profileId": profile_id,
            "similarity": best_score,
            "matched": matched,
            "autoNamed": bool(profile["is_named"] and independent_matches >= 2 and matched),
            "safePreselection": bool(profile["is_named"] and matched),
            "evidenceCount": independent_matches,
        }

    def rematch_speaker_embeddings(
        self,
        meeting_id: str,
        observations: Iterable[dict[str, Any]],
    ) -> dict[str, Any]:
        """Atomically replace only this Meeting's local voice-match evidence.

        Audio decoding and ONNX inference happen before this method is called.
        Consequently an extraction failure leaves every existing observation,
        canonical transcript, speaker label, and confirmed attendee untouched.
        The transaction below stages all candidate decisions before deleting
        old evidence, so a database failure likewise rolls back to the exact
        previous identity state.
        """

        prepared: builtins.list[dict[str, Any]] = []
        seen_segments: set[str] = set()
        for raw in observations:
            speaker_id = str(raw.get("speakerId") or "").strip()
            segment_id = str(raw.get("segmentId") or "").strip()
            if not speaker_id or not segment_id or segment_id in seen_segments:
                raise ValueError("Voice reprocessing requires unique speaker segments.")
            vector = self._weighted_embedding_centroid([(list(raw.get("embedding") or []), 1.0)])
            quality = float(raw.get("quality", 1.0) or 0.0)
            if not math.isfinite(quality):
                raise ValueError("Speaker sample quality must be finite.")
            seen_segments.add(segment_id)
            prepared.append(
                {
                    "speakerId": speaker_id,
                    "segmentId": segment_id,
                    "source": str(raw.get("source") or ""),
                    "speakerLabel": str(raw.get("speakerLabel") or "")[:120],
                    "embedding": vector,
                    "quality": max(0.0, min(1.0, quality)),
                }
            )
        if not prepared:
            raise ValueError("No eligible speaker audio is available to reprocess.")

        grouped: dict[str, builtins.list[dict[str, Any]]] = {}
        for item in prepared:
            grouped.setdefault(item["speakerId"], []).append(item)
        now = _utc_now()
        with db._get_connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM meetings WHERE id=?", (meeting_id,)).fetchone() is None:
                    raise MeetingNotFound(f"Meeting not found: {meeting_id}")
                if not self._speaker_library_enabled_conn(conn):
                    raise VoiceLibraryDisabled("Voice Library is turned off.")

                speaker_ids = sorted(grouped)
                placeholders = ",".join("?" for _ in speaker_ids)
                existing_speaker_ids = {
                    str(row["id"])
                    for row in conn.execute(
                        f"""SELECT id FROM meeting_speakers
                            WHERE meeting_id=? AND id IN ({placeholders})""",
                        (meeting_id, *speaker_ids),
                    ).fetchall()
                }
                for speaker_id, items in grouped.items():
                    if speaker_id in existing_speaker_ids:
                        continue
                    expected_microphone_id = hashlib.sha256(
                        f"{meeting_id}\0canonical\0microphone\0you".encode()
                    ).hexdigest()[:32]
                    if speaker_id != expected_microphone_id or any(item["source"] != "microphone" for item in items):
                        raise MeetingNotFound("Meeting speaker not found")
                    selected_segment_ids = [item["segmentId"] for item in items]
                    selected_placeholders = ",".join("?" for _ in selected_segment_ids)
                    valid_count = int(
                        conn.execute(
                            f"""SELECT COUNT(*) FROM meeting_segments
                                WHERE meeting_id=? AND revision='canonical'
                                  AND source='microphone' AND speaker_id IS NULL
                                  AND id IN ({selected_placeholders})""",
                            (meeting_id, *selected_segment_ids),
                        ).fetchone()[0]
                    )
                    if valid_count != len(selected_segment_ids):
                        raise ValueError("The local microphone segments changed before voice reprocessing completed.")
                    conn.execute(
                        """INSERT INTO meeting_speakers
                           (id,meeting_id,label,display_name,source_hint,profile_id,
                            confidence,created_at,updated_at)
                           VALUES (?,?,?,?,?,NULL,NULL,?,?)""",
                        (
                            speaker_id,
                            meeting_id,
                            "You",
                            "You",
                            "microphone",
                            now,
                            now,
                        ),
                    )
                    conn.execute(
                        """UPDATE meeting_segments SET speaker_id=?,speaker_label='You'
                           WHERE meeting_id=? AND revision='canonical'
                             AND source='microphone' AND speaker_id IS NULL""",
                        (speaker_id, meeting_id),
                    )
                speaker_rows = {
                    str(row["id"]): row
                    for row in conn.execute(
                        f"""SELECT * FROM meeting_speakers
                            WHERE meeting_id=? AND id IN ({placeholders})""",
                        (meeting_id, *speaker_ids),
                    ).fetchall()
                }
                if set(speaker_rows) != set(speaker_ids):
                    raise MeetingNotFound("Meeting speaker not found")
                segment_rows = {
                    str(row["id"]): row
                    for row in conn.execute(
                        f"""SELECT id,speaker_id FROM meeting_segments
                            WHERE meeting_id=? AND speaker_id IN ({placeholders})""",
                        (meeting_id, *speaker_ids),
                    ).fetchall()
                }
                for item in prepared:
                    segment = segment_rows.get(item["segmentId"])
                    if segment is None or str(segment["speaker_id"] or "") != item["speakerId"]:
                        raise ValueError("Voice reprocessing segment does not belong to the selected speaker.")
                replaced_segment_ids = set(segment_rows)

                profiles = conn.execute("SELECT id FROM speaker_profiles").fetchall()
                candidate_centroids: dict[str, builtins.list[float]] = {}
                for profile in profiles:
                    profile_id = str(profile["id"])
                    vectors, _sample_count = self._speaker_profile_vectors_conn(
                        conn,
                        profile_id,
                        exclude_segment_ids=replaced_segment_ids,
                        exclude_meeting_id=meeting_id,
                    )
                    if vectors:
                        candidate_centroids[profile_id] = self._weighted_embedding_centroid(vectors)

                plans: dict[str, dict[str, Any]] = {}
                for speaker_id, items in grouped.items():
                    speaker_centroid = self._weighted_embedding_centroid(
                        [(item["embedding"], max(0.01, item["quality"])) for item in items]
                    )
                    scores = sorted(
                        (
                            sum(left * right for left, right in zip(speaker_centroid, centroid, strict=True)),
                            profile_id,
                        )
                        for profile_id, centroid in candidate_centroids.items()
                    )
                    scores.reverse()
                    best_score = scores[0][0] if scores else -1.0
                    second_score = scores[1][0] if len(scores) > 1 else -1.0
                    matched = bool(
                        scores
                        and best_score >= VOICE_PROFILE_MATCH_THRESHOLD
                        and best_score - second_score >= VOICE_PROFILE_MATCH_MARGIN
                    )
                    profile_id = scores[0][1] if matched else uuid4().hex
                    plans[speaker_id] = {
                        "profileId": profile_id,
                        "matched": matched,
                        "confidence": best_score if matched else 1.0,
                        "centroid": speaker_centroid,
                        "items": items,
                    }

                old_profile_ids = {str(row["profile_id"]) for row in speaker_rows.values() if row["profile_id"]}
                if replaced_segment_ids:
                    replaced_placeholders = ",".join("?" for _ in replaced_segment_ids)
                    conn.execute(
                        f"""DELETE FROM speaker_profile_observations
                            WHERE meeting_id=?
                              AND segment_id IN ({replaced_placeholders})""",
                        (meeting_id, *sorted(replaced_segment_ids)),
                    )

                for speaker_id, plan in plans.items():
                    profile_id = str(plan["profileId"])
                    if not plan["matched"]:
                        conn.execute(
                            """INSERT INTO speaker_profiles
                               (id,display_name,embedding_json,embedding_blob,is_named,
                                sample_count,created_at,updated_at)
                               VALUES (?,?,?, ?,0,0,?,?)""",
                            (
                                profile_id,
                                _generated_speaker_profile_name(profile_id),
                                "[]",
                                self._embedding_blob(plan["centroid"]),
                                now,
                                now,
                            ),
                        )
                    target_centroid = candidate_centroids.get(profile_id, plan["centroid"])
                    for item in plan["items"]:
                        similarity = sum(
                            left * right for left, right in zip(item["embedding"], target_centroid, strict=True)
                        )
                        observation_id = hashlib.sha256(f"{profile_id}:{item['segmentId']}".encode()).hexdigest()[:32]
                        conn.execute(
                            """INSERT INTO speaker_profile_observations
                               (id,profile_id,meeting_id,segment_id,similarity,
                                embedding_blob,quality,created_at)
                               VALUES (?,?,?,?,?,?,?,?)""",
                            (
                                observation_id,
                                profile_id,
                                meeting_id,
                                item["segmentId"],
                                similarity,
                                self._embedding_blob(item["embedding"]),
                                item["quality"],
                                now,
                            ),
                        )
                    conn.execute(
                        """UPDATE meeting_speakers SET profile_id=?,confidence=?,updated_at=?
                           WHERE meeting_id=? AND id=?""",
                        (
                            profile_id,
                            plan["confidence"],
                            now,
                            meeting_id,
                            speaker_id,
                        ),
                    )

                affected_profiles = old_profile_ids | {str(plan["profileId"]) for plan in plans.values()}
                for profile_id in affected_profiles:
                    self._recompute_speaker_profile_conn(conn, profile_id, now)

                # Keep confirmed Outlook/manual identities intact. A label that
                # was previously sourced from a Voice profile follows the new
                # profile only when it is still a named, safe match.
                for speaker_id, plan in plans.items():
                    speaker = speaker_rows[speaker_id]
                    if str(speaker["display_name_source"] or "") != "profile":
                        continue
                    profile = conn.execute(
                        "SELECT display_name,is_named FROM speaker_profiles WHERE id=?",
                        (plan["profileId"],),
                    ).fetchone()
                    display_name = (
                        str(profile["display_name"])
                        if profile is not None and bool(profile["is_named"])
                        else str(speaker["label"] or "")
                    )
                    display_source = "profile" if profile is not None and bool(profile["is_named"]) else "anonymous"
                    conn.execute(
                        """UPDATE meeting_speakers SET display_name=?,
                           display_name_source=?,updated_at=?
                           WHERE meeting_id=? AND id=?""",
                        (display_name, display_source, now, meeting_id, speaker_id),
                    )
                    conn.execute(
                        """UPDATE meeting_segments SET speaker_label=?
                           WHERE meeting_id=? AND speaker_id=?""",
                        (display_name, meeting_id, speaker_id),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

        detail = self.detail(meeting_id)
        return {
            "meetingId": meeting_id,
            "processedSpeakerCount": len(plans),
            "processedSegmentCount": len(prepared),
            "speakers": detail["speakers"],
        }

    def delete_speaker_profile(self, profile_id: str) -> bool:
        with db._get_connection() as conn:
            conn.execute(
                """UPDATE meeting_segments SET speaker_label=(
                     SELECT label FROM meeting_speakers s WHERE s.id=meeting_segments.speaker_id
                   ) WHERE speaker_id IN (
                     SELECT id FROM meeting_speakers
                     WHERE profile_id=? AND display_name_source='profile'
                   )""",
                (profile_id,),
            )
            conn.execute(
                """UPDATE meeting_speakers SET
                   display_name=CASE WHEN display_name_source='profile' THEN label ELSE display_name END,
                   display_name_source=CASE WHEN display_name_source='profile' THEN 'anonymous' ELSE display_name_source END,
                   profile_id=NULL,confidence=NULL WHERE profile_id=?""",
                (profile_id,),
            )
            cursor = conn.execute("DELETE FROM speaker_profiles WHERE id = ?", (profile_id,))
            conn.commit()
        return bool(cursor.rowcount)

    def rename_speaker_profile(self, profile_id: str, display_name: str) -> dict[str, Any]:
        name = " ".join(str(display_name).split()).strip()
        if not name:
            raise ValueError("Speaker profile name is required.")
        if len(name) > 120:
            raise ValueError("Speaker profile name must be 120 characters or fewer.")
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._speaker_library_enabled_conn(conn):
                raise VoiceLibraryDisabled("Voice Library is turned off.")
            cursor = conn.execute(
                "UPDATE speaker_profiles SET display_name=?,is_named=1,updated_at=? WHERE id=?",
                (name, now, profile_id),
            )
            if not cursor.rowcount:
                raise MeetingNotFound("Speaker profile not found")
            conn.execute(
                """UPDATE meeting_speakers SET display_name=?,display_name_source='profile'
                   WHERE profile_id=? AND confidence IS NOT NULL AND confidence>=0.82
                     AND display_name_source<>'manual'""",
                (name, profile_id),
            )
            conn.execute(
                """UPDATE meeting_segments SET speaker_label=?
                   WHERE speaker_id IN (
                     SELECT id FROM meeting_speakers
                     WHERE profile_id=? AND confidence IS NOT NULL AND confidence>=0.82
                       AND display_name_source='profile'
                   )""",
                (name, profile_id),
            )
            conn.commit()
        return {
            "id": profile_id,
            "displayName": name,
            "isNamed": True,
            "updatedAt": now,
        }

    def delete_all_speaker_profiles(self) -> int:
        with db._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE meeting_segments SET speaker_label=(
                     SELECT label FROM meeting_speakers s WHERE s.id=meeting_segments.speaker_id
                   ) WHERE speaker_id IN (
                     SELECT id FROM meeting_speakers WHERE display_name_source='profile'
                   )"""
            )
            conn.execute(
                """UPDATE meeting_speakers SET
                   display_name=CASE WHEN display_name_source='profile' THEN label ELSE display_name END,
                   display_name_source=CASE WHEN display_name_source='profile' THEN 'anonymous' ELSE display_name_source END,
                   profile_id=NULL,confidence=NULL"""
            )
            cursor = conn.execute("DELETE FROM speaker_profiles")
            conn.execute(
                """INSERT INTO speaker_library_state(id,enabled,updated_at)
                   VALUES (1,0,?)
                   ON CONFLICT(id) DO UPDATE SET enabled=0,
                     updated_at=excluded.updated_at""",
                (_utc_now(),),
            )
            conn.commit()
        return int(cursor.rowcount)

    def _recompute_speaker_profile_conn(self, conn: sqlite3.Connection, profile_id: str, now: str) -> bool:
        profile = conn.execute("SELECT is_named FROM speaker_profiles WHERE id=?", (profile_id,)).fetchone()
        if profile is None:
            return False
        vectors, sample_count = self._speaker_profile_vectors_conn(conn, profile_id)
        if not vectors:
            if not bool(profile["is_named"]):
                conn.execute("DELETE FROM speaker_profiles WHERE id=?", (profile_id,))
                return False
            conn.execute(
                "UPDATE speaker_profiles SET embedding_blob=NULL,sample_count=0,updated_at=? WHERE id=?",
                (now, profile_id),
            )
            return True
        centroid = self._weighted_embedding_centroid(vectors)
        conn.execute(
            "UPDATE speaker_profiles SET embedding_blob=?,sample_count=?,updated_at=? WHERE id=?",
            (self._embedding_blob(centroid), sample_count, now, profile_id),
        )
        return True

    def merge_speaker_profiles(self, target_profile_id: str, source_profile_id: str) -> dict[str, Any]:
        if not target_profile_id or not source_profile_id or target_profile_id == source_profile_id:
            raise ValueError("Choose two different speaker profiles to merge.")
        now = _utc_now()
        with db._get_connection() as conn:
            # Serialize the durable consent decision with every profile write.
            # A different process may opt out while this one is still open.
            conn.execute("BEGIN IMMEDIATE")
            if not self._speaker_library_enabled_conn(conn):
                raise VoiceLibraryDisabled("Voice Library is turned off.")
            target = conn.execute(
                """SELECT id,display_name,is_named,enrollment_embedding_blob,enrollment_sample_count,
                          enrollment_weight_sum,enrollment_resultant_norm,enrolled_at
                   FROM speaker_profiles WHERE id=?""",
                (target_profile_id,),
            ).fetchone()
            source = conn.execute(
                """SELECT id,display_name,is_named,enrollment_embedding_blob,enrollment_sample_count,
                          enrollment_weight_sum,enrollment_resultant_norm,enrolled_at
                   FROM speaker_profiles WHERE id=?""",
                (source_profile_id,),
            ).fetchone()
            if target is None or source is None:
                raise MeetingNotFound("Speaker profile not found")
            # A merge must never silently discard the only human-provided
            # Voice Library name. Canonicalize the direction before moving any
            # observations: when exactly one profile is named, that profile is
            # always the durable target regardless of request order.
            if not bool(target["is_named"]) and bool(source["is_named"]):
                target, source = source, target
                target_profile_id, source_profile_id = (
                    source_profile_id,
                    target_profile_id,
                )
            observations = conn.execute(
                "SELECT * FROM speaker_profile_observations WHERE profile_id=?",
                (source_profile_id,),
            ).fetchall()
            for observation in observations:
                replacement_id = hashlib.sha256(
                    f"{target_profile_id}:{observation['segment_id']}".encode()
                ).hexdigest()[:32]
                conn.execute(
                    """INSERT OR REPLACE INTO speaker_profile_observations
                       (id,profile_id,meeting_id,segment_id,similarity,embedding_blob,quality,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        replacement_id,
                        target_profile_id,
                        observation["meeting_id"],
                        observation["segment_id"],
                        observation["similarity"],
                        observation["embedding_blob"],
                        observation["quality"],
                        observation["created_at"],
                    ),
                )
            target_sum, target_count, target_weight = self._enrollment_sum_values(target)
            source_sum, source_count, source_weight = self._enrollment_sum_values(source)
            if target_sum is not None or source_sum is not None:
                merged_sum = [0.0] * 256
                for vector in (target_sum, source_sum):
                    if vector is not None:
                        merged_sum = [left + right for left, right in zip(merged_sum, vector, strict=True)]
                resultant_norm = math.sqrt(sum(value * value for value in merged_sum))
                if not resultant_norm or not math.isfinite(resultant_norm):
                    raise ValueError("Merged speaker enrollment centroid is invalid.")
                merged_centroid = [value / resultant_norm for value in merged_sum]
                conn.execute(
                    """UPDATE speaker_profiles SET enrollment_embedding_blob=?,
                       enrollment_sample_count=?,enrollment_weight_sum=?,
                       enrollment_resultant_norm=?,enrolled_at=?,updated_at=?
                       WHERE id=?""",
                    (
                        self._embedding_blob(merged_centroid),
                        target_count + source_count,
                        target_weight + source_weight,
                        resultant_norm,
                        max(str(target["enrolled_at"] or ""), str(source["enrolled_at"] or "")),
                        now,
                        target_profile_id,
                    ),
                )
            if bool(target["is_named"]):
                # Project the canonical name onto every non-manual Meeting row
                # represented by either profile. This includes target-owned
                # anonymous rows that were previously left behind. Explicit
                # custom or Outlook/manual labels remain untouched.
                conn.execute(
                    """UPDATE meeting_segments SET speaker_label=?
                       WHERE speaker_id IN (
                         SELECT id FROM meeting_speakers
                         WHERE profile_id IN (?,?) AND display_name_source<>'manual'
                       )""",
                    (
                        str(target["display_name"]),
                        target_profile_id,
                        source_profile_id,
                    ),
                )
                conn.execute(
                    """UPDATE meeting_speakers SET profile_id=?,display_name=?,
                       display_name_source='profile',updated_at=?
                       WHERE profile_id IN (?,?) AND display_name_source<>'manual'""",
                    (
                        target_profile_id,
                        str(target["display_name"]),
                        now,
                        target_profile_id,
                        source_profile_id,
                    ),
                )
            target_preview = conn.execute(
                "SELECT 1 FROM speaker_profile_previews WHERE profile_id=?",
                (target_profile_id,),
            ).fetchone()
            if target_preview is None:
                conn.execute(
                    "UPDATE speaker_profile_previews SET profile_id=?,updated_at=? WHERE profile_id=?",
                    (target_profile_id, now, source_profile_id),
                )
            else:
                conn.execute("DELETE FROM speaker_profile_previews WHERE profile_id=?", (source_profile_id,))
            conn.execute(
                """UPDATE meeting_speakers SET profile_id=?,updated_at=?
                   WHERE profile_id IN (?,?)""",
                (
                    target_profile_id,
                    now,
                    target_profile_id,
                    source_profile_id,
                ),
            )
            conn.execute("DELETE FROM speaker_profiles WHERE id=?", (source_profile_id,))
            self._recompute_speaker_profile_conn(conn, target_profile_id, now)
            conn.commit()
        return {"targetProfileId": target_profile_id, "mergedProfileId": source_profile_id}

    def split_speaker_profile(self, meeting_id: str, speaker_id: str) -> dict[str, Any]:
        now = _utc_now()
        with db._get_connection() as conn:
            # The durable opt-in and every observation/profile mutation share
            # one write transaction. A concurrent whole-library delete either
            # runs first and makes this split fail closed, or runs afterwards
            # and removes the split result; it can never be undone by a stale
            # read from another process.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM meetings WHERE id=?", (meeting_id,)).fetchone() is None:
                raise MeetingNotFound(f"Meeting not found: {meeting_id}")
            if not self._speaker_library_enabled_conn(conn):
                raise VoiceLibraryDisabled("Voice Library is turned off.")
            speaker = conn.execute(
                """SELECT profile_id,label,display_name_source FROM meeting_speakers
                   WHERE meeting_id=? AND id=?""",
                (meeting_id, speaker_id),
            ).fetchone()
            if speaker is None:
                raise MeetingNotFound("Meeting speaker not found")
            old_profile_id = str(speaker["profile_id"] or "")
            if not old_profile_id:
                raise ValueError("This meeting speaker is not linked to a Voice Library profile.")
            observations = conn.execute(
                """SELECT o.* FROM speaker_profile_observations o
                   JOIN meeting_segments s ON s.id=o.segment_id
                   WHERE o.profile_id=? AND o.meeting_id=? AND s.speaker_id=?""",
                (old_profile_id, meeting_id, speaker_id),
            ).fetchall()
            if not observations:
                raise ValueError("No speaker observations are available to separate.")
            new_profile_id = uuid4().hex
            conn.execute(
                """INSERT INTO speaker_profiles
                   (id,display_name,embedding_json,embedding_blob,is_named,sample_count,created_at,updated_at)
                   VALUES (?,?,?,NULL,0,0,?,?)""",
                (new_profile_id, f"Speaker {new_profile_id[:6]}", "[]", now, now),
            )
            for observation in observations:
                replacement_id = hashlib.sha256(f"{new_profile_id}:{observation['segment_id']}".encode()).hexdigest()[
                    :32
                ]
                conn.execute(
                    """INSERT INTO speaker_profile_observations
                       (id,profile_id,meeting_id,segment_id,similarity,embedding_blob,quality,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        replacement_id,
                        new_profile_id,
                        observation["meeting_id"],
                        observation["segment_id"],
                        1.0,
                        observation["embedding_blob"],
                        observation["quality"],
                        observation["created_at"],
                    ),
                )
                conn.execute("DELETE FROM speaker_profile_observations WHERE id=?", (observation["id"],))
            conn.execute(
                """UPDATE meeting_speakers SET profile_id=?,confidence=1.0,
                   display_name=CASE WHEN display_name_source='profile' THEN label ELSE display_name END,
                   display_name_source=CASE WHEN display_name_source='profile' THEN 'anonymous' ELSE display_name_source END,
                   updated_at=? WHERE meeting_id=? AND id=?""",
                (new_profile_id, now, meeting_id, speaker_id),
            )
            if str(speaker["display_name_source"] or "") == "profile":
                conn.execute(
                    "UPDATE meeting_segments SET speaker_label=? WHERE meeting_id=? AND speaker_id=?",
                    (str(speaker["label"] or ""), meeting_id, speaker_id),
                )
            self._recompute_speaker_profile_conn(conn, new_profile_id, now)
            self._recompute_speaker_profile_conn(conn, old_profile_id, now)
            conn.execute(
                "DELETE FROM speaker_profile_previews WHERE profile_id=? AND source<>'enrollment'",
                (old_profile_id,),
            )
            conn.commit()
        return {
            "meetingId": meeting_id,
            "speakerId": speaker_id,
            "oldProfileId": old_profile_id,
            "newProfileId": new_profile_id,
        }

    def create_delivery_confirmation(
        self,
        meeting_id: str,
        *,
        fingerprint: str,
    ) -> str:
        """Persist a one-time webhook confirmation token."""

        self.get(meeting_id)
        normalized_fingerprint = str(fingerprint or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", normalized_fingerprint):
            raise ValueError("Invalid delivery confirmation fingerprint.")
        confirmation_token = uuid4().hex
        with db._get_connection() as conn:
            conn.execute(
                """INSERT INTO meeting_delivery_confirmations
                   (confirmation_token,meeting_id,fingerprint,delivery_id,created_at,consumed_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    confirmation_token,
                    meeting_id,
                    normalized_fingerprint,
                    None,
                    _utc_now(),
                    "",
                ),
            )
            conn.commit()
        return confirmation_token

    def claim_delivery_confirmation(
        self,
        meeting_id: str,
        *,
        confirmation_token: str,
        fingerprint: str,
        kind: str,
        target: str,
        request_payload: dict[str, Any],
        status: str = "sending",
    ) -> tuple[dict[str, Any], bool]:
        """Atomically consume a confirmation and create one delivery.

        Replays return the already-created delivery with ``claimed=False``.
        This gives the network layer a durable at-most-once send boundary even
        across concurrent handlers and process restarts.
        """

        token = str(confirmation_token or "").strip()
        normalized_fingerprint = str(fingerprint or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            raise MeetingConflict("Delivery confirmation is invalid or expired.")
        if not re.fullmatch(r"[0-9a-f]{64}", normalized_fingerprint):
            raise MeetingConflict("Delivery confirmation is invalid or expired.")

        now = _utc_now()
        conn = db._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            confirmation = conn.execute(
                """SELECT fingerprint,delivery_id FROM meeting_delivery_confirmations
                   WHERE confirmation_token=? AND meeting_id=?""",
                (token, meeting_id),
            ).fetchone()
            if confirmation is None or not hmac.compare_digest(
                str(confirmation["fingerprint"]),
                normalized_fingerprint,
            ):
                raise MeetingConflict("Delivery confirmation is invalid or expired.")

            existing_delivery_id = str(confirmation["delivery_id"] or "")
            if existing_delivery_id:
                row = conn.execute(
                    "SELECT * FROM meeting_deliveries WHERE id=?",
                    (existing_delivery_id,),
                ).fetchone()
                if row is None:
                    raise MeetingConflict("Delivery confirmation is no longer available.")
                conn.commit()
                return self._delivery(row), False

            delivery_id = uuid4().hex
            conn.execute(
                """INSERT INTO meeting_deliveries
                   (id,meeting_id,kind,target,status,request_json,payload_version,
                    attempt_count,idempotency_key,next_attempt_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    delivery_id,
                    meeting_id,
                    kind,
                    target,
                    status,
                    _json(request_payload),
                    1,
                    0,
                    token,
                    "",
                    now,
                    now,
                ),
            )
            conn.execute(
                """UPDATE meeting_delivery_confirmations
                   SET delivery_id=?,consumed_at=?
                   WHERE confirmation_token=? AND meeting_id=? AND delivery_id IS NULL""",
                (delivery_id, now, token, meeting_id),
            )
            row = conn.execute(
                "SELECT * FROM meeting_deliveries WHERE id=?",
                (delivery_id,),
            ).fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        if row is None:
            raise MeetingNotFound("Meeting delivery not found")
        return self._delivery(row), True

    def create_delivery(
        self,
        meeting_id: str,
        *,
        kind: str,
        target: str,
        request_payload: dict[str, Any],
        status: str = "pending",
    ) -> dict[str, Any]:
        self.get(meeting_id)
        now = _utc_now()
        delivery_id = uuid4().hex
        with db._get_connection() as conn:
            conn.execute(
                """INSERT INTO meeting_deliveries
                   (id,meeting_id,kind,target,status,request_json,payload_version,
                    attempt_count,idempotency_key,next_attempt_at,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    delivery_id,
                    meeting_id,
                    kind,
                    target,
                    status,
                    _json(request_payload),
                    1,
                    0,
                    delivery_id,
                    "",
                    now,
                    now,
                ),
            )
            conn.commit()
        return {
            "id": delivery_id,
            "meetingId": meeting_id,
            "kind": kind,
            "target": target,
            "status": status,
            "request": request_payload,
            "response": {},
            "errorMessage": "",
            "payloadVersion": 1,
            "attemptCount": 0,
            "idempotencyKey": delivery_id,
            "nextAttemptAt": "",
            "createdAt": now,
            "updatedAt": now,
        }

    def update_delivery(
        self,
        delivery_id: str,
        *,
        status: str,
        response_payload: dict[str, Any] | None = None,
        error_message: str = "",
        attempt_count: int | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with db._get_connection() as conn:
            conn.execute(
                """UPDATE meeting_deliveries SET status = ?, response_json = ?, error_message = ?,
                   attempt_count=COALESCE(?,attempt_count),next_attempt_at='',updated_at = ?
                   WHERE id = ?""",
                (status, _json(response_payload or {}), error_message, attempt_count, now, delivery_id),
            )
            row = conn.execute("SELECT * FROM meeting_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            conn.commit()
        if row is None:
            raise MeetingNotFound("Meeting delivery not found")
        return self._delivery(row)

    def deliveries(self, meeting_id: str) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        rows = (
            db._get_connection()
            .execute("SELECT * FROM meeting_deliveries WHERE meeting_id = ? ORDER BY created_at DESC", (meeting_id,))
            .fetchall()
        )
        return [self._delivery(row) for row in rows]

    @staticmethod
    def _delivery(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "meetingId": row["meeting_id"],
            "kind": row["kind"],
            "target": row["target"],
            "status": row["status"],
            "request": _loads(row["request_json"], {}),
            "response": _loads(row["response_json"], {}),
            "errorMessage": row["error_message"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "payloadVersion": row["payload_version"],
            "attemptCount": row["attempt_count"],
            "idempotencyKey": row["idempotency_key"],
            "nextAttemptAt": row["next_attempt_at"],
        }

    def _notes_conn(self, conn: sqlite3.Connection, meeting_id: str) -> builtins.list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM meeting_notes WHERE meeting_id = ? ORDER BY created_at, id", (meeting_id,)
        ).fetchall()
        return [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "body": row["body"],
                "atMs": row["at_ms"],
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in rows
        ]

    def notes(self, meeting_id: str) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        return self._notes_conn(db._get_connection(), meeting_id)

    def _write_segments(
        self,
        meeting_id: str,
        segments: Iterable[dict[str, Any]],
        *,
        replace_revision: str | None = None,
        advance_transcript_version_on_change: bool = False,
        reset_speaker_identity_on_change: bool = False,
    ) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        items = [dict(item) for item in segments]
        if replace_revision not in {None, "live", "canonical"}:
            raise ValueError("Invalid meeting segment revision.")
        if replace_revision is not None:
            for item in items:
                if str(item.get("revision", replace_revision)) != replace_revision:
                    raise ValueError("Replacement segments must share one revision.")
        for item in items:
            start_ms = int(item.get("startMs", 0))
            end_ms = int(item.get("endMs", 0))
            if end_ms < start_ms:
                raise ValueError("Meeting segment endMs must be greater than or equal to startMs.")
            # Normalize the copied input once so persistence and the returned
            # projection cannot disagree when callers supplied numeric strings.
            item["startMs"] = start_ms
            item["endMs"] = end_ms
        created: builtins.list[dict[str, Any]] = []
        now = _utc_now()
        with db._get_connection() as conn:
            # Canonical finalization is a complete snapshot, not a sparse
            # upsert. Delete and insert stay in this one SQLite transaction so
            # retries with fewer turns cannot leave a stale canonical tail.
            prior_snapshot: builtins.list[tuple[Any, ...]] = []
            if replace_revision is not None:
                if advance_transcript_version_on_change:
                    if replace_revision != "canonical":
                        raise ValueError("Only a canonical transcript replacement can advance its version.")
                    prior_snapshot = [
                        tuple(row)
                        for row in conn.execute(
                            """SELECT source,start_ms,end_ms,speaker_label,text,
                                      alignment_quality,sequence
                               FROM meeting_segments
                               WHERE meeting_id=? AND revision='canonical'
                               ORDER BY start_ms,source,sequence,id""",
                            (meeting_id,),
                        ).fetchall()
                    ]
                conn.execute(
                    "DELETE FROM meeting_segments WHERE meeting_id=? AND revision=?",
                    (meeting_id, replace_revision),
                )
            for item in items:
                revision = str(item.get("revision", replace_revision or "live"))
                source = str(item.get("source", "mixed"))
                if revision not in {"live", "canonical"} or source not in {"microphone", "system", "mixed"}:
                    raise ValueError("Invalid meeting segment revision or source.")
                segment_id = str(item.get("id") or uuid4().hex)
                sequence = int(item.get("sequence", len(created)))
                alignment_quality = str(item.get("alignmentQuality") or "estimated")
                if alignment_quality not in ALIGNMENT_QUALITIES:
                    raise ValueError("Invalid meeting segment alignment quality.")
                speaker_label = str(item.get("speakerLabel", "")).strip()
                speaker_id = item.get("speakerId")
                if revision == "canonical" and source == "system" and not speaker_label:
                    speaker_label = MEETING_AUDIO_SPEAKER_LABEL
                if not speaker_id and speaker_label:
                    speaker_id = _stable_meeting_speaker_id(
                        meeting_id,
                        revision,
                        source,
                        speaker_label,
                    )
                if speaker_id:
                    conn.execute(
                        """INSERT INTO meeting_speakers
                           (id,meeting_id,label,display_name,source_hint,profile_id,confidence,created_at,updated_at)
                           VALUES (?,?,?,?,?,NULL,NULL,?,?) ON CONFLICT(id) DO NOTHING""",
                        (speaker_id, meeting_id, speaker_label, speaker_label, source, now, now),
                    )
                values = (
                    segment_id,
                    meeting_id,
                    revision,
                    source,
                    str(item.get("providerSegmentId", "")),
                    speaker_id,
                    speaker_label,
                    item["startMs"],
                    item["endMs"],
                    str(item.get("text", "")),
                    item.get("confidence"),
                    alignment_quality,
                    int(bool(item.get("isFinal", True))),
                    sequence,
                    now,
                )
                conn.execute(
                    """INSERT INTO meeting_segments (
                       id,meeting_id,revision,source,provider_segment_id,speaker_id,speaker_label,
                       start_ms,end_ms,text,confidence,alignment_quality,is_final,sequence,created_at
                       ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(meeting_id,revision,source,sequence) DO UPDATE SET
                       provider_segment_id=excluded.provider_segment_id,speaker_id=excluded.speaker_id,
                       speaker_label=excluded.speaker_label,start_ms=excluded.start_ms,end_ms=excluded.end_ms,
                       text=excluded.text,confidence=excluded.confidence,
                       alignment_quality=excluded.alignment_quality,is_final=excluded.is_final""",
                    values,
                )
                created.append(
                    {
                        **item,
                        "id": segment_id,
                        "meetingId": meeting_id,
                        "revision": revision,
                        "source": source,
                        "speakerId": speaker_id,
                        "speakerLabel": speaker_label,
                        "alignmentQuality": alignment_quality,
                        "sequence": sequence,
                    }
                )
            if advance_transcript_version_on_change:
                current_snapshot = [
                    tuple(row)
                    for row in conn.execute(
                        """SELECT source,start_ms,end_ms,speaker_label,text,
                                  alignment_quality,sequence
                           FROM meeting_segments
                           WHERE meeting_id=? AND revision='canonical'
                           ORDER BY start_ms,source,sequence,id""",
                        (meeting_id,),
                    ).fetchall()
                ]
                if current_snapshot != prior_snapshot:
                    if reset_speaker_identity_on_change:
                        affected_profile_ids = {
                            str(row[0])
                            for row in conn.execute(
                                """SELECT DISTINCT profile_id
                                   FROM meeting_speakers
                                   WHERE meeting_id=? AND profile_id IS NOT NULL""",
                                (meeting_id,),
                            ).fetchall()
                        }
                        conn.execute(
                            "DELETE FROM speaker_profile_observations WHERE meeting_id=?",
                            (meeting_id,),
                        )
                        conn.execute(
                            """UPDATE meeting_speakers
                               SET display_name=label,
                                   display_name_source='anonymous',
                                   profile_id=NULL,
                                   confidence=NULL,
                                   participant_name='',
                                   participant_address='',
                                   participant_link_source='',
                                   updated_at=?
                               WHERE meeting_id=?""",
                            (now, meeting_id),
                        )
                        for profile_id in affected_profile_ids:
                            self._recompute_speaker_profile_conn(conn, profile_id, now)
                    conn.execute(
                        """UPDATE meetings
                           SET transcript_edit_version=transcript_edit_version+1,
                               updated_at=?
                           WHERE id=?""",
                        (now, meeting_id),
                    )
            conn.commit()
        return created

    def add_segments(self, meeting_id: str, segments: Iterable[dict[str, Any]]) -> builtins.list[dict[str, Any]]:
        """Upsert incremental live/provider segments without removing peers."""
        return self._write_segments(meeting_id, segments)

    def append_live_segment(self, meeting_id: str, segment: dict[str, Any]) -> dict[str, Any]:
        """Allocate and commit one final live segment in a single transaction.

        Live provider callbacks can arrive on independent source tasks. The
        immediate transaction makes sequence allocation and insertion one
        durable operation instead of a racy read followed by a second write.
        Repeated provider ids are idempotent and retain their original sequence.
        """
        item = dict(segment)
        source = str(item.get("source", ""))
        if source not in {"microphone", "system", "mixed"}:
            raise ValueError("Invalid meeting segment source.")
        text = str(item.get("text", ""))
        if not text.strip():
            raise ValueError("Meeting segment text is required.")
        alignment_quality = str(item.get("alignmentQuality") or "estimated")
        if alignment_quality not in ALIGNMENT_QUALITIES:
            raise ValueError("Invalid meeting segment alignment quality.")
        start_ms = max(0, int(item.get("startMs", 0)))
        end_ms = max(start_ms, int(item.get("endMs", start_ms)))
        segment_id = str(item.get("id") or uuid4().hex)
        speaker_label = str(item.get("speakerLabel", "")).strip()
        speaker_id = item.get("speakerId")
        now = _utc_now()

        with db._get_connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM meetings WHERE id=?", (meeting_id,)).fetchone() is None:
                    raise MeetingNotFound(f"Meeting not found: {meeting_id}")
                existing = conn.execute("SELECT * FROM meeting_segments WHERE id=?", (segment_id,)).fetchone()
                if existing is not None:
                    if str(existing["meeting_id"]) != meeting_id or str(existing["revision"]) != "live":
                        raise MeetingConflict("Meeting segment id belongs to another transcript.")
                    conn.commit()
                    return self._segment(existing)

                sequence = int(
                    conn.execute(
                        """SELECT COALESCE(MAX(sequence), -1) + 1
                       FROM meeting_segments
                       WHERE meeting_id=? AND revision='live' AND source=?""",
                        (meeting_id, source),
                    ).fetchone()[0]
                )
                if not speaker_id and speaker_label:
                    speaker_id = hashlib.sha256(
                        f"{meeting_id}\0live\0{source}\0{speaker_label.casefold()}".encode()
                    ).hexdigest()[:32]
                if speaker_id:
                    conn.execute(
                        """INSERT INTO meeting_speakers
                           (id,meeting_id,label,display_name,source_hint,profile_id,confidence,created_at,updated_at)
                           VALUES (?,?,?,?,?,NULL,NULL,?,?) ON CONFLICT(id) DO NOTHING""",
                        (speaker_id, meeting_id, speaker_label, speaker_label, source, now, now),
                    )
                conn.execute(
                    """INSERT INTO meeting_segments (
                       id,meeting_id,revision,source,provider_segment_id,speaker_id,speaker_label,
                       start_ms,end_ms,text,confidence,alignment_quality,is_final,sequence,created_at
                       ) VALUES (?,?, 'live',?,?,?,?,?,?,?,?,?,1,?,?)""",
                    (
                        segment_id,
                        meeting_id,
                        source,
                        str(item.get("providerSegmentId", "")),
                        speaker_id,
                        speaker_label,
                        start_ms,
                        end_ms,
                        text,
                        item.get("confidence"),
                        alignment_quality,
                        sequence,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM meeting_segments WHERE id=?", (segment_id,)).fetchone()
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return self._segment(row)

    def replace_segments(
        self,
        meeting_id: str,
        revision: str,
        segments: Iterable[dict[str, Any]],
        *,
        advance_transcript_version_on_change: bool = False,
        reset_speaker_identity_on_change: bool = False,
    ) -> builtins.list[dict[str, Any]]:
        """Atomically replace one complete transcript revision."""
        return self._write_segments(
            meeting_id,
            segments,
            replace_revision=revision,
            advance_transcript_version_on_change=advance_transcript_version_on_change,
            reset_speaker_identity_on_change=reset_speaker_identity_on_change,
        )

    def edit_segment(
        self,
        meeting_id: str,
        segment_id: str,
        text: str,
        *,
        expected_edit_version: int,
        operation: str = "edit",
    ) -> dict[str, Any]:
        """Append an immutable correction and update the canonical projection."""
        normalized = str(text).strip()
        if not normalized:
            raise ValueError("Transcript segment text cannot be empty.")
        if len(normalized) > 50_000:
            raise ValueError("Transcript segment text is too long.")
        if operation not in {"edit", "undo"}:
            raise ValueError("Invalid transcript edit operation.")
        now = _utc_now()
        with db._get_connection() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                meeting = conn.execute(
                    "SELECT state,transcript_edit_version FROM meetings WHERE id=?",
                    (meeting_id,),
                ).fetchone()
                if meeting is None:
                    raise MeetingNotFound(f"Meeting not found: {meeting_id}")
                if str(meeting["state"]) not in {"ready", "analysis_failed"}:
                    raise MeetingConflict("Transcript corrections are available after final transcription is complete.")
                current_version = int(meeting["transcript_edit_version"] or 0)
                if current_version != int(expected_edit_version):
                    raise MeetingConflict(
                        "The transcript changed in another view. Reload before saving this correction."
                    )
                segment = conn.execute(
                    """SELECT * FROM meeting_segments
                       WHERE id=? AND meeting_id=? AND revision='canonical'""",
                    (segment_id, meeting_id),
                ).fetchone()
                if segment is None:
                    raise MeetingNotFound("Canonical meeting segment not found")
                previous_text = str(segment["text"])
                if normalized == previous_text:
                    conn.commit()
                    return {
                        "meetingId": meeting_id,
                        "segment": self._segment(segment),
                        "transcriptEditVersion": current_version,
                        "outputsStale": self._outputs_stale_conn(conn, meeting_id, current_version),
                        "edit": None,
                    }
                next_version = current_version + 1
                edit_id = uuid4().hex
                conn.execute(
                    """INSERT INTO meeting_segment_edits
                       (id,meeting_id,segment_id,edit_version,operation,previous_text,text,created_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        edit_id,
                        meeting_id,
                        segment_id,
                        next_version,
                        operation,
                        previous_text,
                        normalized,
                        now,
                    ),
                )
                conn.execute(
                    """UPDATE meeting_segments
                       SET text=?,edit_version=?,edited_at=? WHERE id=?""",
                    (normalized, next_version, now, segment_id),
                )
                conn.execute(
                    """UPDATE meetings SET transcript_edit_version=?,updated_at=?
                       WHERE id=?""",
                    (next_version, now, meeting_id),
                )
                updated = conn.execute("SELECT * FROM meeting_segments WHERE id=?", (segment_id,)).fetchone()
                outputs_stale = self._outputs_stale_conn(conn, meeting_id, next_version)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {
            "meetingId": meeting_id,
            "segment": self._segment(updated),
            "transcriptEditVersion": next_version,
            "outputsStale": outputs_stale,
            "edit": {
                "id": edit_id,
                "meetingId": meeting_id,
                "segmentId": segment_id,
                "editVersion": next_version,
                "operation": operation,
                "previousText": previous_text,
                "text": normalized,
                "createdAt": now,
            },
        }

    def undo_segment_edit(
        self,
        meeting_id: str,
        segment_id: str,
        *,
        expected_edit_version: int,
    ) -> dict[str, Any]:
        row = (
            db._get_connection()
            .execute(
                """SELECT previous_text FROM meeting_segment_edits
               WHERE meeting_id=? AND segment_id=?
               ORDER BY edit_version DESC LIMIT 1""",
                (meeting_id, segment_id),
            )
            .fetchone()
        )
        if row is None:
            raise MeetingConflict("This transcript segment has no correction to undo.")
        return self.edit_segment(
            meeting_id,
            segment_id,
            str(row["previous_text"]),
            expected_edit_version=expected_edit_version,
            operation="undo",
        )

    def segment_edit_history(self, meeting_id: str, segment_id: str) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        rows = (
            db._get_connection()
            .execute(
                """SELECT * FROM meeting_segment_edits
               WHERE meeting_id=? AND segment_id=?
               ORDER BY edit_version DESC""",
                (meeting_id, segment_id),
            )
            .fetchall()
        )
        return [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "segmentId": row["segment_id"],
                "editVersion": row["edit_version"],
                "operation": row["operation"],
                "previousText": row["previous_text"],
                "text": row["text"],
                "createdAt": row["created_at"],
            }
            for row in rows
        ]

    @staticmethod
    def _outputs_stale_conn(conn: sqlite3.Connection, meeting_id: str, edit_version: int) -> bool:
        return (
            conn.execute(
                """SELECT 1 FROM meeting_outputs
               WHERE meeting_id=? AND status='completed' AND transcript_edit_version<?
               LIMIT 1""",
                (meeting_id, int(edit_version)),
            ).fetchone()
            is not None
        )

    def search_segments(self, meeting_id: str, query: str, *, limit: int = 40) -> builtins.list[dict[str, Any]]:
        self.get(meeting_id)
        terms = [term for term in re.findall(r"[\w-]+", query, flags=re.UNICODE) if len(term) > 1]
        if not terms:
            return []
        conn = db._get_connection()
        revision = (
            "canonical"
            if conn.execute(
                "SELECT 1 FROM meeting_segments WHERE meeting_id=? AND revision='canonical' LIMIT 1",
                (meeting_id,),
            ).fetchone()
            else "live"
        )
        expression = " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms[:16])
        scoped_expression = (
            f'meeting_id:"{meeting_id.replace(chr(34), chr(34) * 2)}" AND revision:"{revision}" AND ({expression})'
        )
        hits = conn.execute(
            """SELECT s.start_ms,s.end_ms FROM meeting_segments_fts f
               JOIN meeting_segments s ON s.rowid=f.rowid
               WHERE meeting_segments_fts MATCH ? AND f.meeting_id=? AND f.revision=?
               ORDER BY bm25(meeting_segments_fts),s.start_ms LIMIT ?""",
            (scoped_expression, meeting_id, revision, max(1, min(20, limit))),
        ).fetchall()
        if not hits:
            return []
        clauses: builtins.list[str] = []
        params: builtins.list[Any] = [meeting_id]
        for hit in hits:
            clauses.append("(start_ms <= ? AND end_ms >= ?)")
            params.extend([int(hit["end_ms"]) + 30_000, max(0, int(hit["start_ms"]) - 30_000)])
        params.append(max(1, min(100, limit)))
        params.insert(1, revision)
        rows = conn.execute(
            f"""SELECT * FROM meeting_segments WHERE meeting_id=? AND revision=?
                AND ({" OR ".join(clauses)}) ORDER BY start_ms,sequence LIMIT ?""",
            tuple(params),
        ).fetchall()
        return [self._segment(row) for row in rows]

    def detail(self, meeting_id: str, *, revision: str = "canonical") -> dict[str, Any]:
        conn = db._get_connection()
        try:
            # A detail response is one logical document.  Pin every constituent
            # query to the same WAL read snapshot, then release SQLite before
            # doing JSON decoding and response assembly.
            conn.execute("BEGIN")
            meeting_row = conn.execute("SELECT * FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
            if meeting_row is None:
                raise MeetingNotFound(meeting_id)
            rows = conn.execute(
                """SELECT * FROM meeting_segments WHERE meeting_id = ? AND revision = ?
                   ORDER BY start_ms, sequence""",
                (meeting_id, revision),
            ).fetchall()
            effective_revision = revision
            if not rows and revision == "canonical":
                rows = conn.execute(
                    """SELECT * FROM meeting_segments WHERE meeting_id = ? AND revision = 'live'
                       ORDER BY start_ms, sequence""",
                    (meeting_id,),
                ).fetchall()
                effective_revision = "live"
            outputs = conn.execute(
                "SELECT * FROM meeting_outputs WHERE meeting_id = ? ORDER BY created_at",
                (meeting_id,),
            ).fetchall()
            output_versions = conn.execute(
                """SELECT * FROM meeting_output_versions WHERE meeting_id=?
                   ORDER BY kind,schema_version,version""",
                (meeting_id,),
            ).fetchall()
            speaker_rows = conn.execute(
                """SELECT s.*,p.display_name AS profile_display_name,
                          p.is_named AS profile_is_named,
                          (SELECT COUNT(DISTINCT o.segment_id)
                           FROM speaker_profile_observations o
                           JOIN meeting_segments observed ON observed.id=o.segment_id
                           WHERE o.profile_id=s.profile_id
                             AND o.meeting_id=s.meeting_id
                             AND observed.speaker_id=s.id
                             AND o.similarity>=?) AS profile_evidence_count
                   FROM meeting_speakers s
                   LEFT JOIN speaker_profiles p ON p.id=s.profile_id
                   WHERE s.meeting_id=?
                     AND EXISTS(
                       SELECT 1 FROM meeting_segments visible
                       WHERE visible.meeting_id=s.meeting_id
                         AND visible.speaker_id=s.id
                         AND visible.revision=?
                     )
                   ORDER BY s.created_at,s.id""",
                (VOICE_PROFILE_MATCH_THRESHOLD, meeting_id, effective_revision),
            ).fetchall()
            note_rows = conn.execute(
                "SELECT * FROM meeting_notes WHERE meeting_id=? ORDER BY created_at,id",
                (meeting_id,),
            ).fetchall()
            action_item_rows = conn.execute(
                """SELECT a.*,s.display_name AS linked_owner_name
                   FROM meeting_action_items a
                   LEFT JOIN meeting_speakers s
                     ON s.meeting_id=a.meeting_id AND s.id=a.owner_speaker_id
                   WHERE a.meeting_id=? ORDER BY a.created_at,a.id""",
                (meeting_id,),
            ).fetchall()
            audio_gap_rows = conn.execute(
                "SELECT * FROM meeting_audio_gaps WHERE meeting_id=? ORDER BY started_at_ms,id",
                (meeting_id,),
            ).fetchall()
            audio_asset_rows = conn.execute(
                "SELECT * FROM meeting_audio_assets WHERE meeting_id=? ORDER BY created_at,kind",
                (meeting_id,),
            ).fetchall()
            checkpoint_rows = conn.execute(
                """SELECT id,meeting_id,sequence,cutoff_ms,segment_count,sources_json,
                          frontiers_json,commit_ordinal,snapshot_sha256,created_at,updated_at
                   FROM meeting_transcript_checkpoints WHERE meeting_id=? ORDER BY sequence""",
                (meeting_id,),
            ).fetchall()
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise

        meeting = self._meeting(meeting_row)
        meeting["segments"] = [self._segment(row) for row in rows]
        meeting["speakers"] = []
        for row in speaker_rows:
            confidence = row["confidence"]
            confidence_value = (
                float(confidence) if isinstance(confidence, (int, float)) and math.isfinite(float(confidence)) else None
            )
            profile_is_named = bool(row["profile_is_named"])
            can_preselect = bool(
                row["profile_id"]
                and profile_is_named
                and confidence_value is not None
                and confidence_value >= VOICE_PROFILE_MATCH_THRESHOLD
            )
            voice_match = None
            if row["profile_id"]:
                voice_match = {
                    "profileId": row["profile_id"],
                    "displayName": str(row["profile_display_name"] or "")[:120],
                    "confidence": confidence_value,
                    "evidenceCount": int(row["profile_evidence_count"] or 0),
                    "matchState": ("applied" if str(row["display_name_source"] or "") == "profile" else "suggested"),
                    "canPreselect": can_preselect,
                    "requiresConfirmation": True,
                }
            meeting["speakers"].append(
                {
                    "id": row["id"],
                    "meetingId": row["meeting_id"],
                    "label": row["label"],
                    "displayName": row["display_name"],
                    "displayNameSource": row["display_name_source"],
                    "sourceHint": row["source_hint"],
                    "profileId": row["profile_id"],
                    "confidence": confidence_value,
                    "voiceMatch": voice_match,
                    "confirmedAttendee": (
                        {
                            "name": row["participant_name"],
                            "address": row["participant_address"],
                        }
                        if row["participant_address"]
                        else None
                    ),
                    "participantLinkSource": row["participant_link_source"],
                    "createdAt": row["created_at"],
                    "updatedAt": row["updated_at"],
                }
            )
        meeting["notes"] = [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "body": row["body"],
                "atMs": row["at_ms"],
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in note_rows
        ]
        meeting["actionItems"] = [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "text": row["text"],
                "owner": row["linked_owner_name"] or row["owner"],
                "ownerSpeakerId": row["owner_speaker_id"],
                "dueDate": row["due_date"],
                "status": row["status"],
                "segmentIds": _loads(row["segment_ids_json"], []),
                "userModified": bool(row["user_modified"]),
                "provenance": str(row["provenance"] or "automatic"),
                "createdAt": row["created_at"],
                "updatedAt": row["updated_at"],
            }
            for row in action_item_rows
        ]
        meeting["audioGaps"] = [
            {
                "id": row["id"],
                "meetingId": row["meeting_id"],
                "source": row["source"],
                "startedAtMs": row["started_at_ms"],
                "endedAtMs": row["ended_at_ms"],
                "reason": row["reason"],
                "createdAt": row["created_at"],
            }
            for row in audio_gap_rows
        ]
        meeting["audioAssets"] = [self._audio_asset_from_row(row) for row in audio_asset_rows]
        meeting["transcriptCheckpoints"] = [self._checkpoint_dict(row) for row in checkpoint_rows]
        meeting["outputs"] = [
            {
                "id": row["id"],
                "kind": row["kind"],
                "schemaVersion": row["schema_version"],
                "version": row["version"],
                "supersedesId": row["supersedes_id"],
                "transcriptRevision": row["transcript_revision"],
                "provider": row["provider"],
                "transcriptEditVersion": row["transcript_edit_version"],
                "status": row["status"],
                "payload": _loads(row["payload_json"], {}),
                "errorMessage": row["error_message"],
                "updatedAt": row["updated_at"],
            }
            for row in outputs
        ]
        meeting["outputVersions"] = [
            {
                "id": row["id"],
                "kind": row["kind"],
                "schemaVersion": row["schema_version"],
                "version": row["version"],
                "supersedesId": row["supersedes_id"],
                "transcriptRevision": row["transcript_revision"],
                "provider": row["provider"],
                "transcriptEditVersion": row["transcript_edit_version"],
                "status": row["status"],
                "payload": _loads(row["payload_json"], {}),
                "errorMessage": row["error_message"],
                "createdAt": row["created_at"],
            }
            for row in output_versions
        ]
        return meeting

    @staticmethod
    def _meeting(row: sqlite3.Row) -> dict[str, Any]:
        phase = str(row["processing_phase"] or "")
        raw_progress = row["processing_progress"]
        processing_progress = None
        if (
            phase in MEETING_PROCESSING_PHASES
            and isinstance(raw_progress, (int, float))
            and not isinstance(raw_progress, bool)
            and math.isfinite(float(raw_progress))
        ):
            processing_progress = {
                "phase": phase,
                "progress": max(0.0, min(1.0, float(raw_progress))),
                "status": str(row["processing_status"] or ""),
                "updatedAt": str(row["processing_progress_updated_at"] or ""),
            }
        return {
            "id": row["id"],
            "title": row["title"],
            "state": row["state"],
            "language": row["language"],
            "transcriptionMode": row["transcription_mode"],
            "liveProvider": row["live_provider"],
            "finalProvider": row["final_provider"],
            "analysisModel": row["analysis_model"],
            "aecEnabled": bool(row["aec_enabled"]),
            "voiceLibraryEnabled": bool(row["voice_library_enabled"]),
            "consentConfirmed": bool(row["consent_confirmed"]),
            "origin": row["origin"],
            "startedAt": row["started_at"],
            "endedAt": row["ended_at"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "errorCode": row["error_code"],
            "errorMessage": row["error_message"],
            "captureMetadata": _loads(row["capture_metadata_json"], {}),
            "audioRetentionDays": int(row["audio_retention_days"] or 0),
            "smartTurnEnabled": bool(row["smart_turn_enabled"]),
            "autoAnalyze": bool(row["auto_analyze"]),
            "transcriptEditVersion": int(row["transcript_edit_version"] or 0),
            "processingProgress": processing_progress,
        }

    @staticmethod
    def _segment(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "meetingId": row["meeting_id"],
            "revision": row["revision"],
            "source": row["source"],
            "providerSegmentId": row["provider_segment_id"],
            "speakerId": row["speaker_id"],
            "speakerLabel": row["speaker_label"],
            "startMs": row["start_ms"],
            "endMs": row["end_ms"],
            "durationMs": max(0, int(row["end_ms"]) - int(row["start_ms"])),
            "text": row["text"],
            "confidence": row["confidence"],
            "alignmentQuality": row["alignment_quality"],
            "isFinal": bool(row["is_final"]),
            "sequence": row["sequence"],
            "createdAt": row["created_at"],
            "editVersion": int(row["edit_version"] or 0),
            "editedAt": row["edited_at"],
        }
