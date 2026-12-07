"""Speaker attribution, voiceprint library, embeddings, and profile management mixin."""

from __future__ import annotations

import builtins
import hashlib
import io
import math
import re
import sqlite3
import struct
import sys
import wave
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src import database as db
from src.data.meeting_store_models import (
    VOICE_PROFILE_MATCH_MARGIN,
    VOICE_PROFILE_MATCH_THRESHOLD,
    VOICE_PROFILE_PREVIEW_MAX_BYTES,
    VOICE_PROFILE_PREVIEW_SOURCES,
    MeetingNotFound,
    VoiceLibraryDisabled,
    _generated_speaker_profile_name,
    _is_generated_speaker_profile_name,
)


def _utc_now() -> str:
    ms = sys.modules.get("src.data.meeting_store")
    if ms is not None and hasattr(ms, "_utc_now"):
        return str(ms._utc_now())
    return datetime.now(UTC).isoformat()


class _MeetingStoreSpeakersMixin:
    if TYPE_CHECKING:

        def _connect(self) -> sqlite3.Connection: ...

        def get(self, meeting_id: str) -> dict[str, Any]: ...

        def detail(self, meeting_id: str, *, revision: str = "canonical") -> dict[str, Any]: ...

        @staticmethod
        def _audio_asset_from_row(row: sqlite3.Row) -> dict[str, Any]: ...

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
