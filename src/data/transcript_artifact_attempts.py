"""Attempt lifecycle, lease management, route snapshot, and stage recovery mixin."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.data.transcript_artifact_models import (
    ALLOWED_ATTEMPT_TRANSITIONS,
    TERMINAL_ATTEMPT_STATES,
    AlignmentQuality,
    ArtifactConflict,
    ArtifactNotFound,
    AttemptRecord,
    AttemptState,
    InvalidAttemptTransition,
    NormalizedStageResult,
    RecoveryBundle,
    RouteSnapshot,
    RouteSnapshotDraft,
    SourceAsset,
    SourceAssetState,
    StageUnit,
    TrackDerivationResult,
    TrackRecoveryBundle,
    TrackStageResult,
    _alignment_quality,
    _attempt_state,
    _canonical_json,
    _json_array,
    _json_object,
    _normalize_text,
    _now,
    _now_iso,
    _parse_iso,
    _safe_scalar,
    _sha256_text,
    _speaker_key,
    _validate_safe_persisted_json,
)


class _TranscriptArtifactAttemptsMixin:
    """Mixin owning attempt state transitions, leases, route snapshots, and recovery queries."""

    _db_path: Path

    def _connect(self) -> sqlite3.Connection:
        raise NotImplementedError

    def _fault(self, name: str, conn: sqlite3.Connection) -> None:
        raise NotImplementedError

    @staticmethod
    def _attempt_from_row(row: sqlite3.Row) -> AttemptRecord:
        return AttemptRecord(
            id=str(row["id"]),
            transcript_id=str(row["transcript_id"]),
            attempt_number=int(row["attempt_number"]),
            workload=str(row["workload"]),
            state=AttemptState(str(row["state"])),
            state_version=int(row["state_version"]),
            expected_head_generation=int(row["expected_head_generation"]),
            lease_owner=str(row["lease_owner"] or ""),
            lease_expires_at=str(row["lease_expires_at"] or ""),
            error_code=str(row["error_code"] or ""),
            error_message=str(row["error_message"] or ""),
            canonical_artifact_id=str(row["canonical_artifact_id"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            finished_at=str(row["finished_at"] or ""),
        )

    @staticmethod
    def _snapshot_from_row(row: sqlite3.Row) -> RouteSnapshot:
        snapshot = RouteSnapshot(
            id=str(row["id"]),
            attempt_id=str(row["attempt_id"]),
            transcript_id=str(row["transcript_id"]),
            workload=str(row["workload"]),
            source_track=str(row["source_track"]),
            provider=str(row["provider"]),
            model=str(row["model"]),
            transport=str(row["transport"]),
            language=str(row["language"]),
            response_shape=str(row["response_shape"]),
            timestamp_mode=str(row["timestamp_mode"]),
            diarization_mode=str(row["diarization_mode"]),
            parser_id=str(row["parser_id"]),
            parser_version=str(row["parser_version"]),
            request_options=_json_object(row["request_options_json"]),
            local_worker_manifest=_json_object(row["local_worker_manifest_json"]),
            snapshot_sha256=str(row["snapshot_sha256"]),
            created_at=str(row["created_at"]),
        )
        payload = {
            "workload": snapshot.workload,
            "sourceTrack": snapshot.source_track,
            "provider": snapshot.provider,
            "model": snapshot.model,
            "transport": snapshot.transport,
            "language": snapshot.language,
            "responseShape": snapshot.response_shape,
            "timestampMode": snapshot.timestamp_mode,
            "diarizationMode": snapshot.diarization_mode,
            "parserId": snapshot.parser_id,
            "parserVersion": snapshot.parser_version,
            "requestOptions": snapshot.request_options,
            "localWorkerManifest": snapshot.local_worker_manifest,
        }
        if _sha256_text(_canonical_json(payload)) != snapshot.snapshot_sha256:
            raise ArtifactConflict("Route snapshot checksum validation failed.")
        return snapshot

    @staticmethod
    def _coerce_stage_unit(value: StageUnit | Mapping[str, Any]) -> StageUnit:
        if isinstance(value, StageUnit):
            return value
        return StageUnit(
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
    def _validated_unit(cls, value: StageUnit | Mapping[str, Any]) -> StageUnit:
        unit = cls._coerce_stage_unit(value)
        start_ms = int(unit.start_ms)
        end_ms = int(unit.end_ms)
        if isinstance(unit.start_ms, bool) or isinstance(unit.end_ms, bool):
            raise ValueError("Stage timestamps must be integer milliseconds.")
        if start_ms != unit.start_ms or end_ms != unit.end_ms or start_ms < 0 or end_ms < start_ms:
            raise ValueError("Stage timestamps must be ordered integer milliseconds.")
        text = _normalize_text(unit.text)
        if not text:
            raise ValueError("Stage units must contain text.")
        return StageUnit(
            source_track=_safe_scalar(unit.source_track, field_name="source_track"),
            start_ms=start_ms,
            end_ms=end_ms,
            text=text,
            speaker_key=_speaker_key(unit.speaker_key),
            speaker_label=_safe_scalar(unit.speaker_label, field_name="speaker_label", allow_empty=True),
            timing_origin=_safe_scalar(unit.timing_origin, field_name="timing_origin"),
            speaker_origin=_safe_scalar(unit.speaker_origin, field_name="speaker_origin"),
            alignment_quality=_alignment_quality(unit.alignment_quality),
            provider_native_id=_safe_scalar(unit.provider_native_id, field_name="provider_native_id", allow_empty=True),
        )

    @staticmethod
    def _unit_json(unit: StageUnit) -> dict[str, Any]:
        quality = (
            unit.alignment_quality.value
            if isinstance(unit.alignment_quality, AlignmentQuality)
            else str(unit.alignment_quality)
        )
        return {
            "sourceTrack": unit.source_track,
            "startMs": unit.start_ms,
            "endMs": unit.end_ms,
            "text": unit.text,
            "speakerKey": _speaker_key(unit.speaker_key),
            "speakerLabel": unit.speaker_label,
            "timingOrigin": unit.timing_origin,
            "speakerOrigin": unit.speaker_origin,
            "alignmentQuality": quality,
            "providerNativeId": unit.provider_native_id,
        }

    @classmethod
    def _stage_from_row(cls, row: sqlite3.Row) -> NormalizedStageResult:
        units = tuple(cls._validated_unit(unit) for unit in _json_array(row["units_json"]))
        return NormalizedStageResult(
            id=str(row["id"]),
            attempt_id=str(row["attempt_id"]),
            route_snapshot_id=str(row["route_snapshot_id"]),
            transcript_text=str(row["transcript_text"] or ""),
            units=units,
            evidence=_json_object(row["evidence_json"]),
            result_sha256=str(row["result_sha256"]),
            created_at=str(row["created_at"]),
        )

    @classmethod
    def _track_stage_from_row(cls, row: sqlite3.Row) -> TrackStageResult:
        units = tuple(cls._validated_unit(unit) for unit in _json_array(row["units_json"]))
        return TrackStageResult(
            id=str(row["id"]),
            attempt_id=str(row["attempt_id"]),
            route_snapshot_id=str(row["route_snapshot_id"]),
            source_track=str(row["source_track"]),
            transcript_text=str(row["transcript_text"] or ""),
            units=units,
            evidence=_json_object(row["evidence_json"]),
            result_sha256=str(row["result_sha256"]),
            created_at=str(row["created_at"]),
        )

    @classmethod
    def _track_derivation_from_row(cls, row: sqlite3.Row) -> TrackDerivationResult:
        units = tuple(cls._validated_unit(unit) for unit in _json_array(row["units_json"]))
        return TrackDerivationResult(
            id=str(row["id"]),
            attempt_id=str(row["attempt_id"]),
            route_snapshot_id=str(row["route_snapshot_id"]),
            parent_stage_result_id=str(row["parent_stage_result_id"]),
            source_track=str(row["source_track"]),
            derivation_kind=str(row["derivation_kind"]),
            units=units,
            evidence=_json_object(row["evidence_json"]),
            result_sha256=str(row["result_sha256"]),
            created_at=str(row["created_at"]),
        )

    @classmethod
    def _verify_track_stage_result(cls, stage: TrackStageResult, snapshot: RouteSnapshot) -> None:
        payload = {
            "sourceTrack": stage.source_track,
            "transcriptText": stage.transcript_text,
            "units": [cls._unit_json(unit) for unit in stage.units],
            "evidence": stage.evidence,
            "routeSnapshotSha256": snapshot.snapshot_sha256,
            "provider": snapshot.provider,
            "model": snapshot.model,
            "parserId": snapshot.parser_id,
            "parserVersion": snapshot.parser_version,
        }
        if stage.route_snapshot_id != snapshot.id or _sha256_text(_canonical_json(payload)) != stage.result_sha256:
            raise ArtifactConflict("Track stage-result checksum validation failed.")

    @classmethod
    def _verify_track_derivation(
        cls,
        derivation: TrackDerivationResult,
        snapshot: RouteSnapshot,
        parent: TrackStageResult,
    ) -> None:
        payload = {
            "sourceTrack": derivation.source_track,
            "derivationKind": derivation.derivation_kind,
            "parentStageResultId": parent.id,
            "parentStageResultSha256": parent.result_sha256,
            "units": [cls._unit_json(unit) for unit in derivation.units],
            "evidence": derivation.evidence,
            "routeSnapshotSha256": snapshot.snapshot_sha256,
        }
        if (
            derivation.route_snapshot_id != snapshot.id
            or derivation.parent_stage_result_id != parent.id
            or derivation.source_track != parent.source_track
            or _sha256_text(_canonical_json(payload)) != derivation.result_sha256
        ):
            raise ArtifactConflict("Track derivation checksum validation failed.")

    @classmethod
    def _verify_stage_result(cls, stage: NormalizedStageResult, snapshot: RouteSnapshot) -> None:
        payload = {
            "transcriptText": stage.transcript_text,
            "units": [cls._unit_json(unit) for unit in stage.units],
            "evidence": stage.evidence,
            "routeSnapshotSha256": snapshot.snapshot_sha256,
            "provider": snapshot.provider,
            "model": snapshot.model,
            "responseShape": snapshot.response_shape,
            "parserId": snapshot.parser_id,
            "parserVersion": snapshot.parser_version,
        }
        if stage.route_snapshot_id != snapshot.id or _sha256_text(_canonical_json(payload)) != stage.result_sha256:
            raise ArtifactConflict("Normalized stage-result checksum validation failed.")

    @staticmethod
    def _asset_from_row(row: sqlite3.Row) -> SourceAsset:
        return SourceAsset(
            id=str(row["id"]),
            transcript_id=str(row["transcript_id"]),
            source_track=str(row["source_track"]),
            asset_kind=str(row["asset_kind"]),
            purpose=str(row["purpose"]),
            state=SourceAssetState(str(row["state"])),
            state_version=int(row["state_version"]),
            relative_path=str(row["relative_path"] or ""),
            sha256=str(row["sha256"]),
            byte_count=int(row["byte_count"]),
            tombstone_reason=str(row["tombstone_reason"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            purged_at=str(row["purged_at"] or ""),
        )

    def create_attempt(
        self,
        *,
        transcript_id: str,
        workload: str,
        attempt_id: str | None = None,
        expected_head_generation: int | None = None,
    ) -> AttemptRecord:
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        workload = _safe_scalar(workload, field_name="workload")
        attempt_id = _safe_scalar(attempt_id or uuid4().hex, field_name="attempt_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if existing is not None:
                record = self._attempt_from_row(existing)
                if record.transcript_id != transcript_id or record.workload != workload:
                    raise ArtifactConflict("Attempt id is already bound to different work.")
                if expected_head_generation is not None and record.expected_head_generation != int(
                    expected_head_generation
                ):
                    raise ArtifactConflict("Attempt id is already bound to a different head generation.")
                conn.commit()
                return record
            if conn.execute("SELECT 1 FROM transcripts WHERE id = ?", (transcript_id,)).fetchone() is None:
                raise ArtifactNotFound(f"Transcript {transcript_id!r} does not exist.")
            head = conn.execute(
                "SELECT generation FROM canonical_transcript_heads WHERE transcript_id = ?",
                (transcript_id,),
            ).fetchone()
            current_generation = int(head["generation"]) if head else 0
            frozen_generation = (
                current_generation if expected_head_generation is None else int(expected_head_generation)
            )
            if frozen_generation < 0:
                raise ValueError("expected_head_generation must be non-negative.")
            attempt_number = int(
                conn.execute(
                    "SELECT COALESCE(MAX(attempt_number), 0) + 1 AS n "
                    "FROM transcription_attempts WHERE transcript_id = ?",
                    (transcript_id,),
                ).fetchone()["n"]
            )
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO transcription_attempts
                    (id, transcript_id, attempt_number, workload, state, state_version,
                     expected_head_generation, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    attempt_id,
                    transcript_id,
                    attempt_number,
                    workload,
                    AttemptState.QUEUED.value,
                    frozen_generation,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            conn.commit()
            return self._attempt_from_row(row)
        except Exception:
            conn.rollback()
            raise

    def get_attempt(self, attempt_id: str) -> AttemptRecord | None:
        row = self._connect().execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
        return self._attempt_from_row(row) if row else None

    def require_attempt(self, attempt_id: str) -> AttemptRecord:
        record = self.get_attempt(attempt_id)
        if record is None:
            raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
        return record

    @staticmethod
    def _require_lease(row: sqlite3.Row, lease_owner: str, *, now: datetime) -> None:
        current_owner = str(row["lease_owner"] or "")
        expires = _parse_iso(str(row["lease_expires_at"] or ""))
        if current_owner:
            if current_owner != lease_owner:
                raise ArtifactConflict("Attempt lease is owned by another worker.")
            if expires is None or expires <= now:
                raise ArtifactConflict("Attempt lease has expired and must be reacquired.")
        elif lease_owner:
            raise ArtifactConflict("Attempt must be leased before a leased transition.")

    def acquire_attempt_lease(
        self,
        attempt_id: str,
        *,
        owner: str,
        expected_version: int,
        ttl_seconds: float = 60.0,
    ) -> AttemptRecord:
        owner = _safe_scalar(owner, field_name="lease owner")
        if ttl_seconds <= 0 or ttl_seconds > 86_400:
            raise ValueError("ttl_seconds must be greater than zero and at most one day.")
        conn = self._connect()
        now = _now()
        expires_at = (now + timedelta(seconds=float(ttl_seconds))).isoformat()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            current = self._attempt_from_row(row)
            if current.state in TERMINAL_ATTEMPT_STATES:
                raise ArtifactConflict("Terminal attempts cannot be leased.")
            if current.state_version != expected_version:
                raise ArtifactConflict("Attempt state version changed.")
            current_expiry = _parse_iso(current.lease_expires_at)
            if (
                current.lease_owner
                and current.lease_owner != owner
                and current_expiry is not None
                and current_expiry > now
            ):
                raise ArtifactConflict("Attempt lease is owned by another worker.")
            cursor = conn.execute(
                """
                UPDATE transcription_attempts
                SET lease_owner = ?, lease_expires_at = ?, state_version = state_version + 1,
                    updated_at = ?
                WHERE id = ? AND state_version = ?
                """,
                (owner, expires_at, now.isoformat(), attempt_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Attempt lease CAS lost.")
            persisted = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            conn.commit()
            return self._attempt_from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def renew_attempt_lease(
        self,
        attempt_id: str,
        *,
        owner: str,
        expected_version: int,
        ttl_seconds: float = 60.0,
    ) -> AttemptRecord:
        """Extend an owned lease without changing workflow state or its CAS version.

        Long provider uploads/polls can legitimately outlive the initial lease.  A
        heartbeat must not increment ``state_version`` because the worker may be
        holding that version for the next durable state transition.
        """
        owner = _safe_scalar(owner, field_name="lease owner")
        if ttl_seconds <= 0 or ttl_seconds > 86_400:
            raise ValueError("ttl_seconds must be greater than zero and at most one day.")
        conn = self._connect()
        now = _now()
        expires_at = (now + timedelta(seconds=float(ttl_seconds))).isoformat()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            current = self._attempt_from_row(row)
            if current.state in TERMINAL_ATTEMPT_STATES:
                raise ArtifactConflict("Terminal attempts cannot renew a lease.")
            if current.state_version != expected_version or current.lease_owner != owner:
                raise ArtifactConflict("Attempt lease renewal CAS lost.")
            current_expiry = _parse_iso(current.lease_expires_at)
            if current_expiry is None or current_expiry <= now:
                raise ArtifactConflict("Expired attempt leases must be reacquired.")
            cursor = conn.execute(
                """
                UPDATE transcription_attempts
                SET lease_expires_at = ?, updated_at = ?
                WHERE id = ? AND state_version = ? AND lease_owner = ?
                """,
                (expires_at, now.isoformat(), attempt_id, expected_version, owner),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Attempt lease renewal CAS lost.")
            persisted = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            conn.commit()
            return self._attempt_from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def release_attempt_lease(
        self,
        attempt_id: str,
        *,
        owner: str,
        expected_version: int,
    ) -> AttemptRecord:
        """Relinquish a live or expired lease without changing workflow state."""
        owner = _safe_scalar(owner, field_name="lease owner")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            current = self._attempt_from_row(row)
            if current.state in TERMINAL_ATTEMPT_STATES:
                raise ArtifactConflict("Terminal attempt leases are already released.")
            if current.state_version != expected_version or current.lease_owner != owner:
                raise ArtifactConflict("Attempt lease release CAS lost.")
            now = _now_iso()
            cursor = conn.execute(
                """
                UPDATE transcription_attempts
                SET lease_owner = '', lease_expires_at = '',
                    state_version = state_version + 1, updated_at = ?
                WHERE id = ? AND state_version = ? AND lease_owner = ?
                """,
                (now, attempt_id, expected_version, owner),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Attempt lease release CAS lost.")
            persisted = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            conn.commit()
            return self._attempt_from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def claim_recovery_bundle(
        self,
        attempt_id: str,
        *,
        owner: str,
        expected_version: int,
        ttl_seconds: float = 60.0,
    ) -> RecoveryBundle:
        """CAS-claim persisted provider evidence; it never invokes a provider."""
        leased = self.acquire_attempt_lease(
            attempt_id,
            owner=owner,
            expected_version=expected_version,
            ttl_seconds=ttl_seconds,
        )
        bundle = self.get_recovery_bundle(attempt_id)
        if bundle.attempt.state_version != leased.state_version:
            raise ArtifactConflict("Recovery attempt changed after lease acquisition.")
        return bundle

    def transition_attempt(
        self,
        attempt_id: str,
        *,
        expected_state: AttemptState | str,
        expected_version: int,
        new_state: AttemptState | str,
        lease_owner: str = "",
        error_code: str = "",
        error_message: str = "",
    ) -> AttemptRecord:
        expected_state = _attempt_state(expected_state)
        new_state = _attempt_state(new_state)
        if new_state == AttemptState.PROVIDER_RESULT_READY:
            raise InvalidAttemptTransition("Persist the normalized stage result to enter provider_result_ready.")
        if new_state in {AttemptState.COMPLETED, AttemptState.SUPERSEDED}:
            raise InvalidAttemptTransition("Canonical commit owns terminal winner selection.")
        if new_state not in ALLOWED_ATTEMPT_TRANSITIONS[expected_state]:
            raise InvalidAttemptTransition(
                f"Attempt cannot transition from {expected_state.value} to {new_state.value}."
            )
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            current = self._attempt_from_row(row)
            if current.state != expected_state or current.state_version != expected_version:
                raise ArtifactConflict("Attempt state/version CAS lost.")
            self._require_lease(row, lease_owner, now=_now())
            if expected_state == AttemptState.SOURCE_READY and new_state == AttemptState.TRANSCRIBING:
                snapshot_row = conn.execute(
                    "SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?",
                    (attempt_id,),
                ).fetchone()
                if snapshot_row is None:
                    raise ArtifactConflict("A frozen route snapshot is required before transcribing.")
                self._snapshot_from_row(snapshot_row)
            now = _now_iso()
            finished_at = now if new_state in TERMINAL_ATTEMPT_STATES else ""
            clear_lease = new_state in TERMINAL_ATTEMPT_STATES
            cursor = conn.execute(
                """
                UPDATE transcription_attempts
                SET state = ?, state_version = state_version + 1,
                    error_code = ?, error_message = ?, updated_at = ?, finished_at = ?,
                    lease_owner = CASE WHEN ? THEN '' ELSE lease_owner END,
                    lease_expires_at = CASE WHEN ? THEN '' ELSE lease_expires_at END
                WHERE id = ? AND state = ? AND state_version = ?
                """,
                (
                    new_state.value,
                    _safe_scalar(error_code, field_name="error_code", allow_empty=True),
                    _safe_scalar(error_message, field_name="error_message", allow_empty=True),
                    now,
                    finished_at,
                    int(clear_lease),
                    int(clear_lease),
                    attempt_id,
                    expected_state.value,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Attempt state/version CAS lost.")
            persisted = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            conn.commit()
            return self._attempt_from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def persist_route_snapshot(
        self,
        attempt_id: str,
        draft: RouteSnapshotDraft,
        *,
        snapshot_id: str | None = None,
    ) -> RouteSnapshot:
        request_options = _validate_safe_persisted_json(dict(draft.request_options), field_name="request_options")
        worker_manifest = _validate_safe_persisted_json(
            dict(draft.local_worker_manifest), field_name="local_worker_manifest"
        )
        fields = {
            "workload": _safe_scalar(draft.workload, field_name="workload"),
            "sourceTrack": _safe_scalar(draft.source_track, field_name="source_track"),
            "provider": _safe_scalar(draft.provider, field_name="provider"),
            "model": _safe_scalar(draft.model, field_name="model"),
            "transport": _safe_scalar(draft.transport, field_name="transport"),
            "language": _safe_scalar(draft.language, field_name="language"),
            "responseShape": _safe_scalar(draft.response_shape, field_name="response_shape"),
            "timestampMode": _safe_scalar(draft.timestamp_mode, field_name="timestamp_mode"),
            "diarizationMode": _safe_scalar(draft.diarization_mode, field_name="diarization_mode"),
            "parserId": _safe_scalar(draft.parser_id, field_name="parser_id"),
            "parserVersion": _safe_scalar(draft.parser_version, field_name="parser_version"),
            "requestOptions": request_options,
            "localWorkerManifest": worker_manifest,
        }
        _validate_safe_persisted_json(fields, field_name="route_snapshot")
        digest = _sha256_text(_canonical_json(fields))
        snapshot_id = _safe_scalar(snapshot_id or uuid4().hex, field_name="snapshot_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempt_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if attempt_row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            attempt = self._attempt_from_row(attempt_row)
            if attempt.workload != fields["workload"]:
                raise ArtifactConflict("Route workload differs from the frozen attempt workload.")
            existing = conn.execute(
                "SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if existing is not None:
                snapshot = self._snapshot_from_row(existing)
                if snapshot.snapshot_sha256 != digest:
                    raise ArtifactConflict("Route snapshot is immutable.")
                conn.commit()
                return snapshot
            if attempt.state not in {
                AttemptState.QUEUED,
                AttemptState.RESOLVING_SOURCE,
                AttemptState.SOURCE_READY,
            }:
                raise ArtifactConflict("Route snapshot must be frozen before the attempt starts transcribing.")
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO transcription_route_snapshots
                    (id, attempt_id, transcript_id, workload, source_track, provider, model,
                     transport, language, response_shape, timestamp_mode, diarization_mode,
                     parser_id, parser_version, request_options_json,
                     local_worker_manifest_json, snapshot_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    snapshot_id,
                    attempt_id,
                    attempt.transcript_id,
                    fields["workload"],
                    fields["sourceTrack"],
                    fields["provider"],
                    fields["model"],
                    fields["transport"],
                    fields["language"],
                    fields["responseShape"],
                    fields["timestampMode"],
                    fields["diarizationMode"],
                    fields["parserId"],
                    fields["parserVersion"],
                    _canonical_json(request_options),
                    _canonical_json(worker_manifest),
                    digest,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM transcription_route_snapshots WHERE id = ?", (snapshot_id,)).fetchone()
            conn.commit()
            return self._snapshot_from_row(row)
        except Exception:
            conn.rollback()
            raise

    def get_route_snapshot(self, attempt_id: str) -> RouteSnapshot | None:
        row = (
            self._connect()
            .execute("SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?", (attempt_id,))
            .fetchone()
        )
        return self._snapshot_from_row(row) if row else None

    def persist_stage_result(
        self,
        attempt_id: str,
        *,
        expected_version: int,
        transcript_text: str,
        units: Sequence[StageUnit | Mapping[str, Any]],
        evidence: Mapping[str, Any] | None = None,
        lease_owner: str = "",
        result_id: str | None = None,
    ) -> tuple[NormalizedStageResult, AttemptRecord]:
        validated_units = tuple(self._validated_unit(unit) for unit in units)
        safe_evidence = _validate_safe_persisted_json(dict(evidence or {}), field_name="stage_result.evidence")
        normalized_text = _normalize_text(transcript_text)
        unit_payload = [self._unit_json(unit) for unit in validated_units]
        payload = {
            "transcriptText": normalized_text,
            "units": unit_payload,
            "evidence": safe_evidence,
        }
        result_id = _safe_scalar(result_id or uuid4().hex, field_name="result_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempt_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if attempt_row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            attempt = self._attempt_from_row(attempt_row)
            snapshot_row = conn.execute(
                "SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if snapshot_row is None:
                raise ArtifactConflict("A frozen route snapshot is required before provider work.")
            snapshot = self._snapshot_from_row(snapshot_row)
            bound_payload = {
                **payload,
                "routeSnapshotSha256": snapshot.snapshot_sha256,
                "provider": snapshot.provider,
                "model": snapshot.model,
                "responseShape": snapshot.response_shape,
                "parserId": snapshot.parser_id,
                "parserVersion": snapshot.parser_version,
            }
            digest = _sha256_text(_canonical_json(bound_payload))
            existing = conn.execute(
                "SELECT * FROM transcription_stage_results WHERE attempt_id = ?", (attempt_id,)
            ).fetchone()
            if existing is not None:
                stage = self._stage_from_row(existing)
                if stage.result_sha256 != digest:
                    raise ArtifactConflict("Normalized stage result is immutable.")
                if attempt.state not in {
                    AttemptState.PROVIDER_RESULT_READY,
                    AttemptState.DIARIZING,
                    AttemptState.CANONICALIZING,
                    AttemptState.COMMITTING,
                    AttemptState.COMPLETED,
                    AttemptState.SUPERSEDED,
                }:
                    raise ArtifactConflict("Stage result exists in an invalid attempt state.")
                conn.commit()
                return stage, attempt
            if attempt.state != AttemptState.TRANSCRIBING or attempt.state_version != expected_version:
                raise ArtifactConflict("Attempt is not the expected transcribing generation.")
            self._require_lease(attempt_row, lease_owner, now=_now())
            now = _now_iso()
            conn.execute(
                """
                INSERT INTO transcription_stage_results
                    (id, attempt_id, route_snapshot_id, provider, model, response_shape,
                     parser_id, parser_version, transcript_text, units_json, evidence_json,
                     result_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result_id,
                    attempt_id,
                    snapshot.id,
                    snapshot.provider,
                    snapshot.model,
                    snapshot.response_shape,
                    snapshot.parser_id,
                    snapshot.parser_version,
                    normalized_text,
                    _canonical_json(unit_payload),
                    _canonical_json(safe_evidence),
                    digest,
                    now,
                ),
            )
            cursor = conn.execute(
                """
                UPDATE transcription_attempts
                SET state = ?, state_version = state_version + 1, updated_at = ?
                WHERE id = ? AND state = ? AND state_version = ?
                """,
                (
                    AttemptState.PROVIDER_RESULT_READY.value,
                    now,
                    attempt_id,
                    AttemptState.TRANSCRIBING.value,
                    expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise ArtifactConflict("Attempt state/version CAS lost while saving stage result.")
            stage_row = conn.execute("SELECT * FROM transcription_stage_results WHERE id = ?", (result_id,)).fetchone()
            persisted_attempt = conn.execute(
                "SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
            self._fault("after_stage_result_insert", conn)
            conn.commit()
            return self._stage_from_row(stage_row), self._attempt_from_row(persisted_attempt)
        except Exception:
            conn.rollback()
            raise

    def get_stage_result(self, attempt_id: str) -> NormalizedStageResult | None:
        row = (
            self._connect()
            .execute("SELECT * FROM transcription_stage_results WHERE attempt_id = ?", (attempt_id,))
            .fetchone()
        )
        return self._stage_from_row(row) if row else None

    def persist_track_stage_result(
        self,
        attempt_id: str,
        *,
        source_track: str,
        expected_version: int,
        transcript_text: str,
        units: Sequence[StageUnit | Mapping[str, Any]],
        evidence: Mapping[str, Any] | None = None,
        lease_owner: str = "",
        result_id: str | None = None,
    ) -> TrackStageResult:
        source_track = _safe_scalar(source_track, field_name="source_track")
        validated_units = tuple(self._validated_unit(unit) for unit in units)
        if not validated_units or any(unit.source_track != source_track for unit in validated_units):
            raise ValueError("Track stage units must be non-empty and match source_track.")
        safe_evidence = _validate_safe_persisted_json(dict(evidence or {}), field_name="track_stage_result.evidence")
        normalized_text = _normalize_text(transcript_text)
        if not normalized_text:
            raise ValueError("Track stage results require transcript text.")
        result_id = _safe_scalar(result_id or uuid4().hex, field_name="result_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempt_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if attempt_row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            attempt = self._attempt_from_row(attempt_row)
            snapshot_row = conn.execute(
                "SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if snapshot_row is None:
                raise ArtifactConflict("A frozen route snapshot is required before track work.")
            snapshot = self._snapshot_from_row(snapshot_row)
            payload = {
                "sourceTrack": source_track,
                "transcriptText": normalized_text,
                "units": [self._unit_json(unit) for unit in validated_units],
                "evidence": safe_evidence,
                "routeSnapshotSha256": snapshot.snapshot_sha256,
                "provider": snapshot.provider,
                "model": snapshot.model,
                "parserId": snapshot.parser_id,
                "parserVersion": snapshot.parser_version,
            }
            digest = _sha256_text(_canonical_json(payload))
            existing = conn.execute(
                """
                SELECT * FROM transcription_track_stage_results
                WHERE attempt_id = ? AND source_track = ?
                """,
                (attempt_id, source_track),
            ).fetchone()
            if existing is not None:
                stage = self._track_stage_from_row(existing)
                if stage.result_sha256 != digest:
                    raise ArtifactConflict("Track stage result is immutable.")
                self._verify_track_stage_result(stage, snapshot)
                conn.commit()
                return stage
            if attempt.state != AttemptState.TRANSCRIBING or attempt.state_version != expected_version:
                raise ArtifactConflict("Attempt is not the expected transcribing generation.")
            self._require_lease(attempt_row, lease_owner, now=_now())
            conn.execute(
                """
                INSERT INTO transcription_track_stage_results
                    (id, attempt_id, route_snapshot_id, source_track, transcript_text,
                     units_json, evidence_json, result_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result_id,
                    attempt_id,
                    snapshot.id,
                    source_track,
                    normalized_text,
                    _canonical_json([self._unit_json(unit) for unit in validated_units]),
                    _canonical_json(safe_evidence),
                    digest,
                    _now_iso(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM transcription_track_stage_results WHERE id = ?",
                (result_id,),
            ).fetchone()
            conn.commit()
            return self._track_stage_from_row(row)
        except Exception:
            conn.rollback()
            raise

    def list_track_stage_results(self, attempt_id: str) -> tuple[TrackStageResult, ...]:
        snapshot = self.get_route_snapshot(attempt_id)
        if snapshot is None:
            return ()
        rows = (
            self._connect()
            .execute(
                """
            SELECT * FROM transcription_track_stage_results
            WHERE attempt_id = ? ORDER BY source_track ASC
            """,
                (attempt_id,),
            )
            .fetchall()
        )
        results = tuple(self._track_stage_from_row(row) for row in rows)
        for result in results:
            self._verify_track_stage_result(result, snapshot)
        return results

    def persist_track_derivation(
        self,
        attempt_id: str,
        *,
        parent_stage_result_id: str,
        source_track: str,
        derivation_kind: str,
        expected_version: int,
        units: Sequence[StageUnit | Mapping[str, Any]],
        evidence: Mapping[str, Any] | None = None,
        lease_owner: str = "",
        result_id: str | None = None,
    ) -> TrackDerivationResult:
        parent_stage_result_id = _safe_scalar(parent_stage_result_id, field_name="parent_stage_result_id")
        source_track = _safe_scalar(source_track, field_name="source_track")
        derivation_kind = _safe_scalar(derivation_kind, field_name="derivation_kind")
        validated_units = tuple(self._validated_unit(unit) for unit in units)
        if not validated_units or any(unit.source_track != source_track for unit in validated_units):
            raise ValueError("Track derivation units must be non-empty and match source_track.")
        safe_evidence = _validate_safe_persisted_json(dict(evidence or {}), field_name="track_derivation.evidence")
        result_id = _safe_scalar(result_id or uuid4().hex, field_name="result_id")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            attempt_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
            if attempt_row is None:
                raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
            attempt = self._attempt_from_row(attempt_row)
            snapshot_row = conn.execute(
                "SELECT * FROM transcription_route_snapshots WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if snapshot_row is None:
                raise ArtifactConflict("A frozen route snapshot is required before derived work.")
            snapshot = self._snapshot_from_row(snapshot_row)
            parent_row = conn.execute(
                "SELECT * FROM transcription_track_stage_results WHERE id = ? AND attempt_id = ?",
                (parent_stage_result_id, attempt_id),
            ).fetchone()
            if parent_row is None:
                raise ArtifactConflict("Track derivation requires its immutable parent stage result.")
            parent = self._track_stage_from_row(parent_row)
            self._verify_track_stage_result(parent, snapshot)
            if parent.source_track != source_track:
                raise ArtifactConflict("Track derivation source does not match its parent.")
            payload = {
                "sourceTrack": source_track,
                "derivationKind": derivation_kind,
                "parentStageResultId": parent.id,
                "parentStageResultSha256": parent.result_sha256,
                "units": [self._unit_json(unit) for unit in validated_units],
                "evidence": safe_evidence,
                "routeSnapshotSha256": snapshot.snapshot_sha256,
            }
            digest = _sha256_text(_canonical_json(payload))
            existing = conn.execute(
                """
                SELECT * FROM transcription_track_derivations
                WHERE attempt_id = ? AND source_track = ? AND derivation_kind = ?
                """,
                (attempt_id, source_track, derivation_kind),
            ).fetchone()
            if existing is not None:
                derivation = self._track_derivation_from_row(existing)
                if derivation.result_sha256 != digest:
                    raise ArtifactConflict("Track derivation is immutable.")
                self._verify_track_derivation(derivation, snapshot, parent)
                conn.commit()
                return derivation
            if attempt.state != AttemptState.TRANSCRIBING or attempt.state_version != expected_version:
                raise ArtifactConflict("Attempt is not the expected transcribing generation.")
            self._require_lease(attempt_row, lease_owner, now=_now())
            conn.execute(
                """
                INSERT INTO transcription_track_derivations
                    (id, attempt_id, route_snapshot_id, parent_stage_result_id,
                     source_track, derivation_kind, units_json, evidence_json,
                     result_sha256, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result_id,
                    attempt_id,
                    snapshot.id,
                    parent.id,
                    source_track,
                    derivation_kind,
                    _canonical_json([self._unit_json(unit) for unit in validated_units]),
                    _canonical_json(safe_evidence),
                    digest,
                    _now_iso(),
                ),
            )
            row = conn.execute("SELECT * FROM transcription_track_derivations WHERE id = ?", (result_id,)).fetchone()
            conn.commit()
            return self._track_derivation_from_row(row)
        except Exception:
            conn.rollback()
            raise

    def list_track_derivations(self, attempt_id: str) -> tuple[TrackDerivationResult, ...]:
        snapshot = self.get_route_snapshot(attempt_id)
        if snapshot is None:
            return ()
        stage_results = {item.id: item for item in self.list_track_stage_results(attempt_id)}
        rows = (
            self._connect()
            .execute(
                """
            SELECT * FROM transcription_track_derivations
            WHERE attempt_id = ? ORDER BY source_track ASC, derivation_kind ASC
            """,
                (attempt_id,),
            )
            .fetchall()
        )
        results = tuple(self._track_derivation_from_row(row) for row in rows)
        for result in results:
            parent = stage_results.get(result.parent_stage_result_id)
            if parent is None:
                raise ArtifactConflict("Track derivation parent is missing.")
            self._verify_track_derivation(result, snapshot, parent)
        return results

    def latest_resumable_track_attempt(
        self,
        transcript_id: str,
        *,
        now: datetime | None = None,
    ) -> TrackRecoveryBundle | None:
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        now = (now or _now()).astimezone(UTC)
        rows = (
            self._connect()
            .execute(
                """
            SELECT a.id
            FROM transcription_attempts a
            WHERE a.transcript_id = ? AND a.state = ?
              AND (a.lease_owner = '' OR a.lease_expires_at = '' OR a.lease_expires_at <= ?)
              AND EXISTS (
                  SELECT 1 FROM transcription_track_stage_results t
                  WHERE t.attempt_id = a.id
              )
            ORDER BY a.updated_at DESC, a.id DESC
            """,
                (transcript_id, AttemptState.TRANSCRIBING.value, now.isoformat()),
            )
            .fetchall()
        )
        for row in rows:
            attempt = self.require_attempt(str(row["id"]))
            snapshot = self.get_route_snapshot(attempt.id)
            results = self.list_track_stage_results(attempt.id)
            if snapshot is not None and results:
                return TrackRecoveryBundle(
                    attempt,
                    snapshot,
                    results,
                    self.list_track_derivations(attempt.id),
                )
        return None

    def get_recovery_bundle(self, attempt_id: str) -> RecoveryBundle:
        conn = self._connect()
        attempt_row = conn.execute("SELECT * FROM transcription_attempts WHERE id = ?", (attempt_id,)).fetchone()
        if attempt_row is None:
            raise ArtifactNotFound(f"Attempt {attempt_id!r} does not exist.")
        attempt = self._attempt_from_row(attempt_row)
        if attempt.state not in {
            AttemptState.PROVIDER_RESULT_READY,
            AttemptState.DIARIZING,
            AttemptState.CANONICALIZING,
            AttemptState.COMMITTING,
        }:
            raise ArtifactConflict("Attempt has no recoverable provider result.")
        snapshot = self.get_route_snapshot(attempt_id)
        stage = self.get_stage_result(attempt_id)
        if snapshot is None or stage is None:
            raise ArtifactConflict("Recoverable attempt is missing immutable provider evidence.")
        self._verify_stage_result(stage, snapshot)
        return RecoveryBundle(attempt=attempt, route_snapshot=snapshot, stage_result=stage)

    def list_recoverable_provider_results(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
    ) -> tuple[RecoveryBundle, ...]:
        now = (now or _now()).astimezone(UTC)
        limit = max(0, min(int(limit), 1000))
        rows = (
            self._connect()
            .execute(
                """
            SELECT id FROM transcription_attempts
            WHERE state IN (?, ?, ?, ?)
              AND (lease_owner = '' OR lease_expires_at = '' OR lease_expires_at <= ?)
            ORDER BY updated_at ASC, id ASC
            LIMIT ?
            """,
                (
                    AttemptState.PROVIDER_RESULT_READY.value,
                    AttemptState.DIARIZING.value,
                    AttemptState.CANONICALIZING.value,
                    AttemptState.COMMITTING.value,
                    now.isoformat(),
                    limit,
                ),
            )
            .fetchall()
        )
        bundles: list[RecoveryBundle] = []
        for row in rows:
            bundle = self.get_recovery_bundle(str(row["id"]))
            expires = _parse_iso(bundle.attempt.lease_expires_at)
            if not bundle.attempt.lease_owner or expires is None or expires <= now:
                bundles.append(bundle)
        return tuple(bundles)

    def latest_recoverable_for_transcript(
        self,
        transcript_id: str,
        *,
        now: datetime | None = None,
    ) -> RecoveryBundle | None:
        """Return the newest unleased recoverable result for one transcript."""
        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        now = (now or _now()).astimezone(UTC)
        rows = (
            self._connect()
            .execute(
                """
            SELECT id FROM transcription_attempts
            WHERE transcript_id = ? AND state IN (?, ?, ?, ?)
              AND (lease_owner = '' OR lease_expires_at = '' OR lease_expires_at <= ?)
            ORDER BY updated_at DESC, id DESC
            """,
                (
                    transcript_id,
                    AttemptState.PROVIDER_RESULT_READY.value,
                    AttemptState.DIARIZING.value,
                    AttemptState.CANONICALIZING.value,
                    AttemptState.COMMITTING.value,
                    now.isoformat(),
                ),
            )
            .fetchall()
        )
        for row in rows:
            bundle = self.get_recovery_bundle(str(row["id"]))
            expiry = _parse_iso(bundle.attempt.lease_expires_at)
            if not bundle.attempt.lease_owner or expiry is None or expiry <= now:
                return bundle
        return None

    def recoverable_provider_results_for_transcript(
        self,
        transcript_id: str,
        *,
        limit: int = 16,
    ) -> tuple[RecoveryBundle, ...]:
        """Return bounded durable provider results without claiming a lease.

        Startup reconciliation uses this only to repair the narrow crash gap
        between stage persistence and the job's exact attempt binding.  The
        caller must require a unique candidate before binding it.
        """

        transcript_id = _safe_scalar(transcript_id, field_name="transcript_id")
        rows = (
            self._connect()
            .execute(
                """
            SELECT id FROM transcription_attempts
            WHERE transcript_id = ? AND state IN (?, ?, ?, ?)
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
                (
                    transcript_id,
                    AttemptState.PROVIDER_RESULT_READY.value,
                    AttemptState.DIARIZING.value,
                    AttemptState.CANONICALIZING.value,
                    AttemptState.COMMITTING.value,
                    max(1, min(64, int(limit))),
                ),
            )
            .fetchall()
        )
        return tuple(self.get_recovery_bundle(str(row["id"])) for row in rows)
