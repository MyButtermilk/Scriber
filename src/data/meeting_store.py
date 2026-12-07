"""Persistent meeting workspace data model."""

from __future__ import annotations

import builtins
import math
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from src import database as db
from src.data.meeting_store_audio import _MeetingStoreAudioMixin
from src.data.meeting_store_models import (
    _MEETING_NOTE_WRITER_ID_RE as _MEETING_NOTE_WRITER_ID_RE,
)
from src.data.meeting_store_models import (
    ALIGNMENT_QUALITIES as ALIGNMENT_QUALITIES,
)
from src.data.meeting_store_models import (
    ALLOWED_TRANSITIONS as ALLOWED_TRANSITIONS,
)
from src.data.meeting_store_models import (
    AUDIO_ASSET_TRACK_MANIFEST_VERSION as AUDIO_ASSET_TRACK_MANIFEST_VERSION,
)
from src.data.meeting_store_models import (
    AUDIO_ASSET_TRACK_SOURCES as AUDIO_ASSET_TRACK_SOURCES,
)
from src.data.meeting_store_models import (
    FINAL_PROVIDER_RETRY_STATES as FINAL_PROVIDER_RETRY_STATES,
)
from src.data.meeting_store_models import (
    MAX_MEETING_NOTE_BODY_UTF8_BYTES as MAX_MEETING_NOTE_BODY_UTF8_BYTES,
)
from src.data.meeting_store_models import (
    MAX_MEETING_NOTE_WRITE_GENERATION as MAX_MEETING_NOTE_WRITE_GENERATION,
)
from src.data.meeting_store_models import (
    MEETING_AUDIO_SPEAKER_LABEL as MEETING_AUDIO_SPEAKER_LABEL,
)
from src.data.meeting_store_models import (
    MEETING_OUTPUTS_FTS_SCHEMA_KEY as MEETING_OUTPUTS_FTS_SCHEMA_KEY,
)
from src.data.meeting_store_models import (
    MEETING_OUTPUTS_FTS_SCHEMA_VERSION as MEETING_OUTPUTS_FTS_SCHEMA_VERSION,
)
from src.data.meeting_store_models import (
    MEETING_PROCESSING_PHASES as MEETING_PROCESSING_PHASES,
)
from src.data.meeting_store_models import (
    MEETING_PROCESSING_STATE_BY_PHASE as MEETING_PROCESSING_STATE_BY_PHASE,
)
from src.data.meeting_store_models import (
    MEETING_SEGMENTS_FTS_SCHEMA_KEY as MEETING_SEGMENTS_FTS_SCHEMA_KEY,
)
from src.data.meeting_store_models import (
    MEETING_SEGMENTS_FTS_SCHEMA_VERSION as MEETING_SEGMENTS_FTS_SCHEMA_VERSION,
)
from src.data.meeting_store_models import (
    MEETING_STATES as MEETING_STATES,
)
from src.data.meeting_store_models import (
    OPEN_STATES as OPEN_STATES,
)
from src.data.meeting_store_models import (
    TERMINAL_STATES as TERMINAL_STATES,
)
from src.data.meeting_store_models import (
    TRANSCRIPT_CHECKPOINT_BASE_INTERVAL as TRANSCRIPT_CHECKPOINT_BASE_INTERVAL,
)
from src.data.meeting_store_models import (
    TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION as TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION,
)
from src.data.meeting_store_models import (
    VOICE_PROFILE_MATCH_MARGIN as VOICE_PROFILE_MATCH_MARGIN,
)
from src.data.meeting_store_models import (
    VOICE_PROFILE_MATCH_THRESHOLD as VOICE_PROFILE_MATCH_THRESHOLD,
)
from src.data.meeting_store_models import (
    VOICE_PROFILE_PREVIEW_MAX_BYTES as VOICE_PROFILE_PREVIEW_MAX_BYTES,
)
from src.data.meeting_store_models import (
    VOICE_PROFILE_PREVIEW_SOURCES as VOICE_PROFILE_PREVIEW_SOURCES,
)
from src.data.meeting_store_models import (
    InvalidMeetingTransition as InvalidMeetingTransition,
)
from src.data.meeting_store_models import (
    MeetingConflict as MeetingConflict,
)
from src.data.meeting_store_models import (
    MeetingCreate as MeetingCreate,
)
from src.data.meeting_store_models import (
    MeetingNotFound as MeetingNotFound,
)
from src.data.meeting_store_models import (
    MeetingStoreError as MeetingStoreError,
)
from src.data.meeting_store_models import (
    VoiceLibraryDisabled as VoiceLibraryDisabled,
)
from src.data.meeting_store_models import (
    _action_collision_id as _action_collision_id,
)
from src.data.meeting_store_models import (
    _action_segment_ids as _action_segment_ids,
)
from src.data.meeting_store_models import (
    _action_semantic_key as _action_semantic_key,
)
from src.data.meeting_store_models import (
    _action_user_match_score as _action_user_match_score,
)
from src.data.meeting_store_models import (
    _generated_speaker_profile_name as _generated_speaker_profile_name,
)
from src.data.meeting_store_models import (
    _is_generated_speaker_profile_name as _is_generated_speaker_profile_name,
)
from src.data.meeting_store_models import (
    _json as _json,
)
from src.data.meeting_store_models import (
    _loads as _loads,
)
from src.data.meeting_store_models import (
    _normalized_meeting_note_body as _normalized_meeting_note_body,
)
from src.data.meeting_store_models import (
    _stable_meeting_speaker_id as _stable_meeting_speaker_id,
)
from src.data.meeting_store_models import (
    _utc_now as _utc_now,
)
from src.data.meeting_store_models import (
    valid_mix_inputs as valid_mix_inputs,
)
from src.data.meeting_store_schema import _MeetingStoreSchemaMixin
from src.data.meeting_store_segments import _MeetingStoreSegmentsMixin
from src.data.meeting_store_speakers import _MeetingStoreSpeakersMixin


class MeetingStore(
    _MeetingStoreSchemaMixin,
    _MeetingStoreAudioMixin,
    _MeetingStoreSpeakersMixin,
    _MeetingStoreSegmentsMixin,
):
    """Transactional SQLite store for meetings, audio assets, speakers, and segments."""

    def _connect(self) -> sqlite3.Connection:
        return db._get_connection()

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
