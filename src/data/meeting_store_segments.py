"""Delivery tracking, transcript segment persistence/editing, search, and detail hydration mixin."""

from __future__ import annotations

import builtins
import hashlib
import hmac
import math
import re
import sqlite3
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src import database as db
from src.data.meeting_store_models import (
    ALIGNMENT_QUALITIES,
    MEETING_AUDIO_SPEAKER_LABEL,
    MEETING_PROCESSING_PHASES,
    VOICE_PROFILE_MATCH_THRESHOLD,
    MeetingConflict,
    MeetingNotFound,
    _json,
    _loads,
    _stable_meeting_speaker_id,
)


def _utc_now() -> str:
    ms = sys.modules.get("src.data.meeting_store")
    if ms is not None and hasattr(ms, "_utc_now"):
        return str(ms._utc_now())
    return datetime.now(UTC).isoformat()


class _MeetingStoreSegmentsMixin:
    if TYPE_CHECKING:

        def _connect(self) -> sqlite3.Connection: ...

        def get(self, meeting_id: str) -> dict[str, Any]: ...

        def _recompute_speaker_profile_conn(self, conn: sqlite3.Connection, profile_id: str, now: str) -> bool: ...

        @staticmethod
        def _audio_asset_from_row(row: sqlite3.Row) -> dict[str, Any]: ...

        @staticmethod
        def _checkpoint_dict(row: sqlite3.Row) -> dict[str, Any]: ...

        def _audio_assets_conn(self, conn: sqlite3.Connection, meeting_id: str) -> list[dict[str, Any]]: ...

        def _audio_gaps_conn(self, conn: sqlite3.Connection, meeting_id: str) -> list[dict[str, Any]]: ...

        def _transcript_checkpoints_conn(self, conn: sqlite3.Connection, meeting_id: str) -> list[dict[str, Any]]: ...

        def _action_items_conn(self, conn: sqlite3.Connection, meeting_id: str) -> list[dict[str, Any]]: ...

        def _speaker_library_enabled_conn(self, conn: sqlite3.Connection) -> bool: ...

        def chat_threads(self, meeting_id: str) -> list[dict[str, Any]]: ...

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
