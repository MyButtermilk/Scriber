"""Audio chunk checkpointing, reconciliation, assets, and retention mixin for MeetingStore."""

from __future__ import annotations

import builtins
import hashlib
import re
import shutil
import sqlite3
import sys
import wave
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src import database as db
from src.data.meeting_store_models import (
    AUDIO_ASSET_TRACK_MANIFEST_VERSION,
    AUDIO_ASSET_TRACK_SOURCES,
    TRANSCRIPT_CHECKPOINT_BASE_INTERVAL,
    TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION,
    MeetingConflict,
    MeetingNotFound,
    MeetingStoreError,
    _json,
    _loads,
    valid_mix_inputs,
)


def _utc_now() -> str:
    ms = sys.modules.get("src.data.meeting_store")
    if ms is not None and hasattr(ms, "_utc_now"):
        return str(ms._utc_now())
    return datetime.now(UTC).isoformat()


class _MeetingStoreAudioMixin:
    if TYPE_CHECKING:

        def _connect(self) -> sqlite3.Connection: ...

        def get(self, meeting_id: str) -> dict[str, Any]: ...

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
