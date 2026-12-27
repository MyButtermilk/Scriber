"""Terminal job reconciliation, source cleanup, uncertain commit adoption, and startup job resume."""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Awaitable
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.api.transcript_routes import CancellationPersistenceUnavailable
from src.api.upload_policy import ALLOWED_UPLOAD_EXTENSIONS, AUDIO_EXTENSIONS
from src.core.error_diagnostics import exception_diagnostics
from src.core.logging_setup import emit_event
from src.data.job_store import JobRecord, JobStatus, JobType
from src.data.transcript_artifact_store import AttemptState, RecoveryBundle
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.update_admission import update_admission_for
from src.transcript_artifacts import FrozenTranscriptionRoute
from src.web_api_models import TranscriptPersistenceError, TranscriptRecord, _BackgroundCleanupOutcome

if TYPE_CHECKING:
    from src.web_api import TranscriptDeleteStatus


_UNKNOWN_PROVIDER_OUTCOME = (
    "The provider request outcome is unknown after restart; "
    "automatic replay was disabled to avoid duplicate provider work."
)


def _wa() -> Any:
    return sys.modules["src.web_api"]


def _delete_abandoned_parent(transcript_id: str) -> bool:
    """A false delete may mean either an already absent row or a storage error."""
    db = _wa().db
    try:
        return bool(db.delete_transcript(transcript_id) or not db.transcript_exists_or_raise(transcript_id))
    except Exception as exc:
        _wa().logger.warning("Could not verify admission cleanup (error_type={})", type(exc).__name__)
        return False


@dataclass(frozen=True)
class _OrphanUpload:
    directory_identity: tuple[int, int, int]
    source: Path | None = None
    source_identity: tuple[int, int, int, int] | None = None


def _inspect_orphan_upload(directory: Path, rec: TranscriptRecord) -> _OrphanUpload | None:
    """Recognize only a flat, unredirected staging directory with one upload."""
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("Invalid upload root")
    for path in (directory.parent.parent, directory.parent, directory):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Redirected upload directory")
    if directory.resolve(strict=True) != directory:
        raise ValueError("Redirected upload root")
    identity = (info.st_dev, info.st_ino, info.st_mtime_ns)
    entries = directory.iterdir()
    source = next(entries, None)
    if source is None:
        return _OrphanUpload(identity)
    # Preparation can replace the original with its WebM derivative. Never
    # recursively remove a workspace inferred from a redacted history row.
    if directory.name == f"podcast-{rec.id}":
        # A feed title is never a filename. Only the processor's fixed
        # episode name or its prepared WebM derivative belongs here.
        upload_names = {f"episode{suffix}" for suffix in AUDIO_EXTENSIONS} | {"episode.webm"}
    else:
        title = rec.title
        original = Path(title)
        if not title or original.name != title:
            raise ValueError("Ambiguous upload name")
        upload_names = {title, f"{original.stem}.webm"}
        if original.suffix.lower() == ".webm":
            upload_names.add(f"{original.stem}.audio.webm")
        elif not original.suffix:
            upload_names.add(f"{title}{source.suffix}")
    if (
        next(entries, None) is not None
        or source.suffix.lower() not in ALLOWED_UPLOAD_EXTENSIONS
        or source.name.casefold() not in {name.casefold() for name in upload_names}
    ):
        raise ValueError("Ambiguous upload contents")
    info = source.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Unexpected upload file type")
    # Admission persists only after preparation closes the file. A later
    # replacement at the same path does not belong to this provisional row.
    admitted_at = _wa().datetime.fromisoformat(rec.created_at).timestamp()
    if max(info.st_mtime, getattr(info, "st_birthtime", 0.0)) > admitted_at:
        raise ValueError("Upload changed after admission")
    return _OrphanUpload(identity, source, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))


@dataclass(frozen=True)
class _DeferredProviderCheck:
    """Keep only the identity and purpose of one interrupted startup check."""

    transcript_id: str
    result_attempt_id: str
    attempts: int
    updated_at: str
    duration_only: bool

    @classmethod
    def for_job(cls, job: JobRecord, *, duration_only: bool) -> _DeferredProviderCheck:
        return cls(job.transcript_id, job.provider_result_attempt_id, job.attempts, job.updated_at, duration_only)

    def matches(self, job: JobRecord) -> bool:
        return self == self.for_job(job, duration_only=self.duration_only)


class _WebApiJobsRecoveryMixin:
    """Terminal job reconciliation, source cleanup, uncertain commit adoption, and startup job resume."""

    _startup_running_retry_at: float | None = None
    _startup_running_retry_attempt = 0
    _startup_provider_checks: dict[str, _DeferredProviderCheck] | None = None

    def _retain_uncertain_job_projection(self, transcript_id: str, job_id: str) -> None:
        self._job_ids_by_transcript[transcript_id] = job_id
        self._uncertain_job_commits[transcript_id] = job_id
        self._rearm_uncertain_job_reconciliation(transcript_id)

    async def _cleanup_terminal_file_source(
        self,
        rec: TranscriptRecord,
        *,
        reason: str,
    ) -> _BackgroundCleanupOutcome:
        if rec.type == "youtube" and reason in {"transcript_deleted", "terminal_parent_absent"}:
            source_root = (self._downloads_dir / "youtube").resolve()
            source_dir = (source_root / _wa()._safe_work_directory_component(rec.id)).resolve()
            if source_dir.parent != source_root:
                return _BackgroundCleanupOutcome.FAILED
            await _wa().remove_tree_if_exists(source_dir)
            return _BackgroundCleanupOutcome.COMPLETE
        if rec.type != "file":
            return _BackgroundCleanupOutcome.COMPLETE
        try:
            files_root = (self._downloads_dir / "files").resolve()
            if rec.source_url:
                # Legacy non-UUID admissions require the original, explicit
                # path and may not redirect cleanup to another upload.
                original_path = Path(rec.source_url)
                if reason == "startup_orphan" and (
                    not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rec.id)
                    or original_path.parent != self.file_upload_root / rec.id
                    or original_path.parent.is_symlink()
                    or original_path.parent.is_junction()
                    or original_path.is_symlink()
                ):
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
                source_path = original_path.expanduser().resolve()
                if reason == "startup_orphan" and source_path != original_path:
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
                source_dir = source_path.parent
            elif rec.step == "Deleting":
                source_dir = (files_root / _wa()._safe_work_directory_component(rec.id)).resolve()
                source_path = source_dir / "owned-upload"
            else:
                return _BackgroundCleanupOutcome.COMPLETE
        except Exception:
            return _BackgroundCleanupOutcome.FAILED
        if source_dir == files_root or source_dir.parent != files_root or not source_dir.exists():
            return _BackgroundCleanupOutcome.COMPLETE
        cleaned = await self._cleanup_owned_file_source(
            source_path,
            reason=reason,
            transcript_id=rec.id,
        )
        if cleaned or not source_dir.exists():
            return _BackgroundCleanupOutcome.COMPLETE
        return _BackgroundCleanupOutcome.FAILED

    async def _commit_transcript_deletion(
        self,
        rec: TranscriptRecord,
    ) -> tuple[TranscriptDeleteStatus, TranscriptRecord]:
        """Finish one durable deletion intent in restart-safe phase order."""

        transcript_id = rec.id
        try:
            await asyncio.to_thread(
                self._job_store.delete_by_transcript_id,
                transcript_id,
            )
        except Exception as exc:
            _wa().logger.warning(
                "Failed to remove persisted jobs for deleted transcript {}: {}",
                transcript_id,
                exc,
            )
            return "persistence_error", rec

        source_cleanup = await self._cleanup_terminal_file_source(
            rec,
            reason="transcript_deleted",
        )
        await self._request_soniox_cleanup()
        if source_cleanup == _BackgroundCleanupOutcome.FAILED:
            return "persistence_error", rec

        persistence_lock = self._transcript_persistence_lock(transcript_id)
        async with persistence_lock:
            parent_deleted = await asyncio.to_thread(_wa().db.delete_transcript, transcript_id)
        if not parent_deleted:
            try:
                parent_still_exists = await asyncio.to_thread(
                    _wa().db.transcript_exists_or_raise,
                    transcript_id,
                )
            except Exception as exc:
                _wa().logger.warning(
                    "Could not verify transcript deletion {} (error_type={})",
                    transcript_id,
                    type(exc).__name__,
                )
                return "persistence_error", rec
            if parent_still_exists:
                _wa().logger.error(
                    "Refusing to remove transcript from memory after database deletion failed: {}",
                    transcript_id,
                )
                return "persistence_error", rec

        removed = self._remove_from_history(transcript_id) or rec
        self._job_ids_by_transcript.pop(transcript_id, None)
        self._uncertain_job_commits.pop(transcript_id, None)
        self._uncertain_job_reconcile_attempts.pop(transcript_id, None)
        self._startup_orphan_admissions.pop(transcript_id, None)
        self._scheduled_frozen_routes.pop(transcript_id, None)
        try:
            await self._broadcast_history_updated(record=removed, reason="deleted")
        except Exception:
            _wa().logger.exception("Failed to broadcast deleted transcript {}", transcript_id)
        return "deleted", removed

    async def _reconcile_terminal_job_projection(
        self,
        rec: TranscriptRecord,
        job: JobRecord,
        *,
        cleanup_reason: str,
        cleanup_source: bool = True,
    ) -> _BackgroundCleanupOutcome:
        """Settle parent, exact Job, and owned source as one restart-safe protocol."""

        job_id = job.id
        queued_stop = rec._queued_stop
        if (
            queued_stop is not None
            and job != queued_stop
            and not (
                job.status == JobStatus.CANCELED
                and job.id == queued_stop.id
                and job.transcript_id == queued_stop.transcript_id
                and job.created_at == queued_stop.created_at
                and job.attempts == queued_stop.attempts
            )
        ):
            # A peer can finish projecting the stop, explicitly resume the
            # checkpoint, and claim it before this controller even reads it.
            self._discard_job_claim(rec)
            return _BackgroundCleanupOutcome.COMPLETE
        terminal_job_statuses = {
            JobStatus.COMPLETED,
            JobStatus.FAILED,
            JobStatus.CANCELED,
        }
        parent_to_job = {
            "completed": JobStatus.COMPLETED,
            "failed": JobStatus.FAILED,
            "stopped": JobStatus.CANCELED,
        }
        job_to_parent = {value: key for key, value in parent_to_job.items()}

        def adopt_parent(authoritative: TranscriptRecord, exact_job: JobRecord) -> None:
            running_claim = rec._job_claim
            if authoritative.type == "file" and not authoritative.source_url:
                authoritative.source_url = str(exact_job.payload.get("path", "") or "")
            if not authoritative.processing_started_at:
                authoritative.processing_started_at = rec.processing_started_at
            prefer_captions = exact_job.payload.get("preferCaptions")
            if authoritative.type == "youtube" and isinstance(prefer_captions, bool):
                authoritative._youtube_prefer_captions = prefer_captions
            for record_field in fields(TranscriptRecord):
                setattr(rec, record_field.name, getattr(authoritative, record_field.name))
            rec._job_claim = running_claim
            self._add_to_history(rec)

        async def load_parent() -> TranscriptRecord | None:
            try:
                persisted = await asyncio.to_thread(_wa().db.get_transcript, rec.id)
            except Exception as exc:
                _wa().logger.warning(
                    "Could not load transcript parent {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                return None
            if not isinstance(persisted, dict):
                return None
            return self._record_from_persisted_data(persisted)

        authoritative = await load_parent()
        parent_projection_deferred = False
        parent_confirmed_absent = False
        desired_job_status: JobStatus | None = None
        if authoritative is None:
            try:
                parent_confirmed_absent = not await asyncio.to_thread(
                    _wa().db.transcript_exists_or_raise,
                    rec.id,
                )
            except Exception:
                parent_confirmed_absent = False
            if parent_confirmed_absent and job.status in terminal_job_statuses and job.terminal_projection_pending:
                # There is no completed parent content to reconstruct. Keep
                # the exact terminal row as cleanup ownership until its owned
                # source is gone, then remove that row last.
                desired_job_status = job.status
                rec.status = job_to_parent[job.status]
                rec.step = job.last_error or (
                    "Completed"
                    if job.status == JobStatus.COMPLETED
                    else "Stopped by user"
                    if job.status == JobStatus.CANCELED
                    else "Transcription failed"
                )
                parent_projection_deferred = True
            elif job.status in {JobStatus.FAILED, JobStatus.CANCELED} and job.terminal_projection_pending:
                desired_job_status = job.status
                rec.status = job_to_parent[job.status]
                rec.step = job.last_error or (
                    "Stopped by user" if job.status == JobStatus.CANCELED else "Transcription failed"
                )
                parent_projection_deferred = True
            elif rec.status in {"failed", "stopped"} and job.status not in terminal_job_statuses:
                desired_job_status = parent_to_job[rec.status]
                parent_projection_deferred = True
            else:
                rec._persistence_failed = True
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.FAILED
        else:
            parent_status = authoritative.status.strip().lower()
            desired_job_status = parent_to_job.get(parent_status)
            if desired_job_status is not None:
                adopt_parent(authoritative, job)
                if authoritative.step == "Deleting" and cleanup_source:
                    # A durable deletion intent exclusively owns the exact
                    # row and source. The startup deletion sweep preserves its
                    # required Job -> source -> parent commit order.
                    self._retain_uncertain_job_projection(rec.id, job_id)
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
            elif parent_status == "processing":
                if job.status in {JobStatus.QUEUED, JobStatus.RUNNING} and (
                    queued_stop is not None
                    or (rec.status == "stopped" and cleanup_reason in {"terminal_reconciled", "delete_terminalized"})
                ):
                    # The history-only fallback already committed a terminal
                    # parent. A processing row now belongs to a later request.
                    self._discard_job_claim(rec)
                    return _BackgroundCleanupOutcome.COMPLETE
                if job.status in terminal_job_statuses and job.terminal_projection_pending:
                    if job.status == JobStatus.COMPLETED:
                        desired_job_status = JobStatus.FAILED
                        desired_parent_status = "failed"
                        desired_parent_step = (
                            "Completed job recovery lacked a durable completed transcript; "
                            "automatic replay was disabled."
                        )
                    else:
                        desired_job_status = job.status
                        desired_parent_status = job_to_parent[job.status]
                        desired_parent_step = job.last_error or (
                            "Stopped by user" if job.status == JobStatus.CANCELED else "Transcription failed"
                        )
                elif rec.status in {"failed", "stopped"} and job.status not in terminal_job_statuses:
                    desired_job_status = parent_to_job[rec.status]
                    desired_parent_status = rec.status
                    desired_parent_step = rec.step
                else:
                    self._retain_uncertain_job_projection(rec.id, job_id)
                    return _BackgroundCleanupOutcome.FAILED

                # A metadata-only history record must never replace full
                # durable content while projecting a reconstructable terminal.
                adopt_parent(authoritative, job)
                if desired_parent_status == "failed" and desired_parent_step == _UNKNOWN_PROVIDER_OUTCOME:
                    rec.fail_media(_UNKNOWN_PROVIDER_OUTCOME)
                else:
                    rec.status = desired_parent_status
                    rec.step = desired_parent_step
                    rec.updated_at = _wa().datetime.now().isoformat()
                if job.status == JobStatus.CANCELED and desired_parent_status == "stopped":
                    # adopt_parent copied the database fields, so bind the
                    # exact canceled revision again for the guarded write.
                    rec._queued_stop = job
                try:
                    await self._transition_terminal_parent_to_db_async(rec)
                finally:
                    rec._queued_stop = queued_stop
                if rec._job_claim_lost:
                    return _BackgroundCleanupOutcome.COMPLETE
                refreshed_parent = await load_parent()
                if refreshed_parent is not None and refreshed_parent.status in parent_to_job:
                    desired_job_status = parent_to_job[refreshed_parent.status]
                    adopt_parent(refreshed_parent, job)
                else:
                    parent_projection_deferred = True
            else:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.FAILED

        if desired_job_status is None:
            self._retain_uncertain_job_projection(rec.id, job_id)
            return _BackgroundCleanupOutcome.FAILED

        projection_write_required = job.status not in terminal_job_statuses or (
            job.status != desired_job_status and job.terminal_projection_pending
        )
        # A previous failure/stop can be the very revision the user already
        # authorized us to reopen. That old row cannot prove a newer stop.
        parent_projection_durable = (
            not parent_projection_deferred
            and not parent_confirmed_absent
            and not (authoritative and job.resumes_parent(authoritative.status, authoritative.updated_at))
        )
        if projection_write_required:
            try:
                updated = await asyncio.to_thread(
                    self._job_store.mark_terminal_projection_pending,
                    job_id,
                    status=desired_job_status,
                    last_error=("" if desired_job_status == JobStatus.COMPLETED else rec.step),
                    expected_projection=job,
                )
                if not updated:
                    # The writer observed a different revision. Never retry
                    # this projection against the replacement.
                    self._discard_job_claim(rec)
                    return _BackgroundCleanupOutcome.COMPLETE
            except Exception as exc:
                _wa().logger.warning(
                    "Could not persist terminal job projection for {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
            try:
                current = await asyncio.to_thread(self._job_store.get, job_id)
            except Exception as exc:
                _wa().logger.warning(
                    "Could not verify terminal job projection for {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                current = None
            if current is None:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return (
                    _BackgroundCleanupOutcome.DURABLE_PENDING
                    if parent_projection_durable
                    else _BackgroundCleanupOutcome.FAILED
                )
            if current != job and current.status in {JobStatus.QUEUED, JobStatus.RUNNING}:
                # Retaining a stale terminal record for another scan would
                # turn the lost compare-and-swap into a new cancellation.
                self._discard_job_claim(rec)
                return _BackgroundCleanupOutcome.COMPLETE
            job = current

        if job.status != desired_job_status:
            self._retain_uncertain_job_projection(rec.id, job_id)
            return (
                _BackgroundCleanupOutcome.DURABLE_PENDING
                if parent_projection_durable
                else _BackgroundCleanupOutcome.FAILED
            )
        if parent_confirmed_absent:
            if not job.terminal_projection_pending:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.FAILED
            if rec.type == "file" and not rec.source_url:
                rec.source_url = str(job.payload.get("path", "") or "")
            cleanup = await self._cleanup_terminal_file_source(
                rec,
                reason="terminal_parent_absent",
            )
            if cleanup == _BackgroundCleanupOutcome.FAILED:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.DURABLE_PENDING
            try:
                deleted = await asyncio.to_thread(
                    self._job_store.delete_exact,
                    job_id,
                    expected_transcript_id=rec.id,
                )
            except Exception:
                deleted = False
            if not deleted:
                try:
                    exact_job = await asyncio.to_thread(self._job_store.get, job_id)
                except Exception:
                    exact_job = job
                if exact_job is not None:
                    self._retain_uncertain_job_projection(rec.id, job_id)
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
            self._remove_from_history(rec.id)
            self._job_ids_by_transcript.pop(rec.id, None)
            self._uncertain_job_commits.pop(rec.id, None)
            self._uncertain_job_reconcile_attempts.pop(rec.id, None)
            return _BackgroundCleanupOutcome.COMPLETE
        if parent_projection_deferred:
            if job.terminal_projection_pending:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.DURABLE_PENDING
            self._retain_uncertain_job_projection(rec.id, job_id)
            return _BackgroundCleanupOutcome.FAILED
        retain_checkpoint_source = await self._retain_checkpoint_source(rec)
        if cleanup_source and not retain_checkpoint_source:
            cleanup = await self._cleanup_terminal_file_source(
                rec,
                reason=cleanup_reason,
            )
            if cleanup == _BackgroundCleanupOutcome.FAILED:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.DURABLE_PENDING
        if job.terminal_projection_pending and cleanup_source:
            try:
                cleared = await asyncio.to_thread(
                    self._job_store.clear_terminal_projection_pending,
                    job_id,
                    expected_status=job.status,
                    expected_projection=job,
                )
                if not cleared:
                    # A second stop may already need its own projection, even
                    # if its terminal status and attempt number are identical.
                    self._discard_job_claim(rec)
                    self._schedule_retry_scan(0.0)
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
            except Exception as exc:
                _wa().logger.warning(
                    "Could not acknowledge terminal projection {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.DURABLE_PENDING
        self._remember_job_id(rec.id, job_id)
        return _BackgroundCleanupOutcome.COMPLETE

    async def _cleanup_owned_file_source(
        self,
        source_path: str | Path,
        *,
        reason: str,
        transcript_id: str = "",
    ) -> bool:
        """Remove only per-upload directories owned by Scriber."""
        try:
            files_root = (self._downloads_dir / "files").resolve()
            file_dir = Path(source_path).expanduser().resolve().parent
            owned_upload_dir = file_dir != files_root and file_dir.parent == files_root
            if not owned_upload_dir:
                if file_dir.exists():
                    _wa().logger.debug("Preserving source outside the Scriber upload workspace")
                return False
            if not file_dir.exists():
                return False
            await self._release_source_directory(transcript_id, file_dir, reason=f"file_{reason}_task_released")
            emit_event(
                _wa().logger.bind(component="web_api"),
                "Owned file source removed",
                event="file.cleanup.completed",
                workflow="file",
                stage="cleanup",
                outcome="success",
                transcript_id=transcript_id or None,
                trace_id=self._trace_id_for(transcript_id),
                meta={"reason": reason},
            )
            return True
        except Exception as exc:
            emit_event(
                _wa().logger.bind(component="web_api"),
                "Owned file source cleanup failed",
                event="file.cleanup.failed",
                workflow="file",
                stage="cleanup",
                outcome="failure",
                level="WARNING",
                transcript_id=transcript_id or None,
                trace_id=self._trace_id_for(transcript_id),
                meta={"reason": reason, "error_type": type(exc).__name__},
            )
            return False

    async def _settle_terminal_background_job(
        self,
        rec: TranscriptRecord,
        *,
        cleanup_reason: str,
    ) -> _BackgroundCleanupOutcome:
        """Own terminal Job/parent/source projection through cancellation."""

        async def settle_owned() -> _BackgroundCleanupOutcome:
            if rec._job_claim_lost or rec.status not in {"completed", "failed", "stopped"}:
                return _BackgroundCleanupOutcome.COMPLETE
            job_id = self._job_ids_by_transcript.get(rec.id)
            if rec._queued_stop is not None and job_id != rec._queued_stop.id:
                # The durable stop belongs to an exact queued revision.
                # Never save this snapshot over a later resume or deletion.
                self._discard_job_claim(rec)
                self._schedule_retry_scan(1.0)
                return _BackgroundCleanupOutcome.DURABLE_PENDING
            if not job_id:
                saved = await self._save_transcript_to_db_async(rec)
                if saved is False:
                    return _BackgroundCleanupOutcome.FAILED
                return await self._cleanup_terminal_file_source(rec, reason=cleanup_reason)
            try:
                job = await asyncio.to_thread(self._job_store.get, job_id)
            except Exception as exc:
                _wa().logger.warning(
                    "Could not inspect terminal job {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                if rec._queued_stop is not None:
                    self._discard_job_claim(rec)
                    self._schedule_retry_scan(1.0)
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.FAILED
            if not self._job_claim_matches(rec, job):
                return _BackgroundCleanupOutcome.COMPLETE
            if job is None and rec._queued_stop is not None:
                self._discard_job_claim(rec)
                return _BackgroundCleanupOutcome.COMPLETE
            if job is None:
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.FAILED
            return await self._reconcile_terminal_job_projection(
                rec,
                job,
                cleanup_reason=cleanup_reason,
            )

        outcome, pending_cancel = await await_with_delayed_cancellation(settle_owned())
        if pending_cancel is not None:
            raise pending_cancel
        return outcome

    async def _finalize_canceled_background_job(self, rec: TranscriptRecord) -> None:
        """Persist and publish the terminal state reached after task cancellation."""
        rec.status = "stopped"
        rec.step = "Stopped by user"
        rec.updated_at = _wa().datetime.now().isoformat()
        pending_cancel: asyncio.CancelledError | None = None
        outcome = _BackgroundCleanupOutcome.FAILED
        try:
            outcome = await self._settle_terminal_background_job(rec, cleanup_reason="canceled")
        except asyncio.CancelledError as exc:
            pending_cancel = exc
        if rec._job_claim_lost:
            if pending_cancel is not None:
                raise pending_cancel
            return
        if pending_cancel is not None:
            await self._broadcast_history_updated(record=rec, reason="canceled")
            raise pending_cancel
        if outcome == _BackgroundCleanupOutcome.FAILED:
            # Neither the parent nor the exact Job owns a durable no-replay
            # intent. Keep the public operation retriable instead of exposing
            # a terminal in-memory state that a second stop cannot settle.
            rec.status = "processing"
            rec.step = "Cancellation pending"
            rec.updated_at = _wa().datetime.now().isoformat()
            await self._broadcast_history_updated(
                record=rec,
                reason="cancel_persistence_failed",
            )
            raise CancellationPersistenceUnavailable("Cancellation could not acquire durable lifecycle ownership")
        self._emit_workflow_event(
            message="Background transcription canceled",
            event="api.job.canceled",
            workflow=rec.type,
            stage="canceled",
            record=rec,
            outcome="cancelled",
            meta={"to_status": "stopped"},
        )
        await self._broadcast_history_updated(record=rec, reason="canceled")

    def _schedule_youtube_job(self, rec: TranscriptRecord, *, resumed: bool = False) -> bool:
        if rec.id in self._running_tasks:
            return False

        async def _runner() -> None:
            provider: str | None = None
            frozen_route: FrozenTranscriptionRoute | None = None
            try:
                claimed = await self._set_job_running_async(rec.id)
                if not claimed:
                    return
                rec._job_claim = claimed
                frozen_route = await self._load_or_freeze_background_route(
                    rec,
                    workload="youtube",
                    allow_unready_provider=rec._youtube_prefer_captions is True,
                )
                provider = frozen_route.provider
            except asyncio.CancelledError:
                if not self._shutting_down:
                    await self._finalize_canceled_background_job(rec)
                raise
            except Exception as exc:
                if not await self._schedule_retry_if_allowed(rec, exc):
                    rec.fail_media(self._provider_user_error(exc, provider=provider or "").message)
                if rec._job_claim_lost:
                    return
                rec.updated_at = _wa().datetime.now().isoformat()
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
                await self._broadcast_history_updated(record=rec, reason="job_failed")
                await self._settle_terminal_background_job(rec, cleanup_reason="job_failed")
                return
            try:
                self._scheduled_frozen_routes[rec.id] = frozen_route
                await self._run_youtube_transcription(
                    rec,
                    provider=provider,
                )
                used_provider = rec._youtube_stt_provider_used
                if used_provider and rec.status == "completed":
                    self._record_provider_success(used_provider)
            except asyncio.CancelledError:
                if not self._shutting_down:
                    await self._finalize_canceled_background_job(rec)
                raise
            except Exception as exc:
                _wa().logger.error(
                    "YouTube background job failed outside the transcription runner ({})", exception_diagnostics(exc)
                )
                if not await self._schedule_retry_if_allowed(rec, exc):
                    rec.fail_media(self._provider_user_error(exc, provider=provider or "").message)
                if rec._job_claim_lost:
                    return
                rec.updated_at = _wa().datetime.now().isoformat()
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
                await self._broadcast_history_updated(record=rec, reason="job_failed")
            finally:
                self._scheduled_frozen_routes.pop(rec.id, None)
                if rec.status != "stopped":
                    await self._settle_terminal_background_job(rec, cleanup_reason=rec.status)

        task_name = f"youtube_transcribe_{rec.id}" if not resumed else f"youtube_resume_{rec.id}"
        task = asyncio.create_task(_runner(), name=task_name)
        self._register_task(rec.id, task)
        return True

    def _schedule_file_job(self, rec: TranscriptRecord, file_path: Path, *, resumed: bool = False) -> bool:
        if rec.id in self._running_tasks:
            return False

        async def _runner() -> None:
            frozen_route: FrozenTranscriptionRoute | None = None
            try:
                claimed = await self._set_job_running_async(rec.id)
                if not claimed:
                    return
                rec._job_claim = claimed
                frozen_route = await self._load_or_freeze_background_route(
                    rec,
                    workload="file",
                )
                provider = frozen_route.provider
                self._emit_workflow_event(
                    message="File job claimed",
                    event="api.job.resumed" if resumed else "api.job.running",
                    workflow="file",
                    stage="running",
                    record=rec,
                    provider=provider,
                    outcome="started",
                    meta={"from_status": "queued", "to_status": "running", "resume": resumed},
                )
            except asyncio.CancelledError:
                if not self._shutting_down:
                    await self._finalize_canceled_background_job(rec)
                raise
            except Exception as exc:
                if not await self._schedule_retry_if_allowed(rec, exc):
                    rec.fail_media(self._provider_user_error(exc, provider="").message)
                if rec._job_claim_lost:
                    return
                self._emit_workflow_event(
                    message="File job admission failed",
                    event="api.job.admission_failed",
                    workflow="file",
                    stage="admission",
                    record=rec,
                    level="ERROR",
                    outcome="failure",
                    meta={"error_type": type(exc).__name__, "to_status": rec.status},
                )
                rec.updated_at = _wa().datetime.now().isoformat()
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
                await self._broadcast_history_updated(record=rec, reason="job_failed")
                await self._settle_terminal_background_job(rec, cleanup_reason="job_failed")
                return
            try:
                self._scheduled_frozen_routes[rec.id] = frozen_route
                await self._run_file_transcription(
                    rec,
                    file_path,
                    provider=provider,
                )
                if rec.status == "completed":
                    self._record_provider_success(provider)
            except asyncio.CancelledError:
                if not self._shutting_down:
                    await self._finalize_canceled_background_job(rec)
                raise
            finally:
                self._scheduled_frozen_routes.pop(rec.id, None)
                if rec.status != "stopped":
                    await self._settle_terminal_background_job(rec, cleanup_reason=rec.status)

        task_name = f"file_transcribe_{rec.id}" if not resumed else f"file_resume_{rec.id}"
        task = asyncio.create_task(_runner(), name=task_name)
        self._register_task(rec.id, task)
        return True

    def _build_processing_record_from_job(self, job: JobRecord) -> TranscriptRecord:
        payload = job.payload or {}
        created_at = job.created_at or _wa().datetime.now().isoformat()
        resumed_at = _wa().datetime.now().isoformat()
        created_dt = _wa().datetime.now()
        if created_at:
            try:
                created_dt = _wa().datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            except ValueError, TypeError:
                created_dt = _wa().datetime.now()
        title = str(payload.get("title", "") or "").strip()
        if not title:
            title = "YouTube" if job.job_type == JobType.YOUTUBE else "File"

        source_url = (
            str(payload.get("url", "") or "").strip()
            if job.job_type == JobType.YOUTUBE
            else str(payload.get("path", "") or "").strip()
        )
        rec = TranscriptRecord(
            id=job.transcript_id,
            title=title,
            date=_wa()._format_date_label(created_dt),
            duration=str(payload.get("duration", "") or "--:--"),
            status="processing",
            type="youtube" if job.job_type == JobType.YOUTUBE else "file",
            language=str(payload.get("language", "") or _wa().Config.LANGUAGE or "auto"),
            step="Queued (resumed)",
            source_url=source_url,
            channel=str(payload.get("channel", "") or ""),
            thumbnail_url=str(payload.get("thumbnailUrl", "") or ""),
            created_at=created_at,
            updated_at=resumed_at,
            processing_started_at=resumed_at,
            content="",
            summary="",
            _content_loaded=True,
            _summary_loaded=True,
            _youtube_prefer_captions=(
                bool(payload.get("preferCaptions"))
                if isinstance(payload.get("preferCaptions"), bool)
                else bool(_wa().Config.YOUTUBE_PREFER_CAPTIONS)
            ),
        )
        return rec

    async def _fail_resumed_job(self, rec: TranscriptRecord, message: str) -> None:
        persisted = await asyncio.to_thread(_wa().db.get_transcript, rec.id)
        if isinstance(persisted, dict) and str(persisted.get("status", "")).lower() == "processing":
            source_url = rec.source_url
            processing_started_at = rec.processing_started_at
            authoritative = self._record_from_persisted_data(persisted)
            if authoritative.type == "file" and not authoritative.source_url:
                authoritative.source_url = source_url
            if not authoritative.processing_started_at:
                authoritative.processing_started_at = processing_started_at
            for record_field in fields(TranscriptRecord):
                setattr(rec, record_field.name, getattr(authoritative, record_field.name))
        rec.fail_media(message)
        await self._transition_terminal_parent_to_db_async(rec)
        await self._settle_terminal_background_job(rec, cleanup_reason="resume_failed")
        await self._broadcast_history_updated(record=rec, reason="job_failed")

    async def _reconcile_terminal_background_job(self, rec: TranscriptRecord) -> None:
        """Finish stale job bookkeeping and cleanup after an interrupted runtime."""
        await self._settle_terminal_background_job(rec, cleanup_reason="terminal_reconciled")

    @staticmethod
    def _timeout_seconds(env_key: str, default_seconds: float) -> float:
        raw = _wa().os.getenv(env_key, "").strip()
        if not raw:
            return default_seconds
        try:
            parsed = float(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
        return default_seconds

    def _pipeline_transcription_timeout_seconds(
        self,
        pipeline: Any,
        *,
        env_key: str,
    ) -> float:
        configured = self._timeout_seconds(env_key, 600.0)
        # Keep an explicit operator/test timeout exact. Duration scaling is the
        # safe default when no override is supplied.
        raw_override = _wa().os.getenv(env_key, "").strip()
        if raw_override:
            try:
                if float(raw_override) > 0.0:
                    return configured
            except ValueError:
                pass
        scaler = getattr(pipeline, "_direct_file_workflow_timeout_seconds", None)
        if not callable(scaler):
            return configured
        return float(scaler(minimum_seconds=configured))

    async def _await_with_timeout(
        self,
        operation: Awaitable[Any],
        *,
        timeout_seconds: float,
        timeout_label: str,
    ) -> Any:
        try:
            return await asyncio.wait_for(operation, timeout=timeout_seconds)
        except TimeoutError as exc:
            raise TimeoutError(f"{timeout_label} timed out after {timeout_seconds:.1f}s") from exc

    async def _repair_startup_artifact_duration(self, rec: TranscriptRecord, job: JobRecord) -> bool:
        """Validate the exact paid result even when its duration rounds down to zero."""
        bundle = await self._provider_result_bundle_for_attempt_async(job.provider_result_attempt_id)
        if (
            bundle.attempt.state != AttemptState.COMPLETED
            or bundle.attempt.transcript_id != rec.id
            or not self._persisted_job_route_matches_bundle(job.payload.get("executionRoute"), bundle)
        ):
            return False
        head = await asyncio.to_thread(self._transcript_artifacts.get_head, rec.id)
        if head is None:
            return False
        artifact = await asyncio.to_thread(self._transcript_artifacts.get_artifact, head.artifact_id)
        if artifact is None or artifact.attempt_id != bundle.attempt.id:
            return False

        # A nonempty subsecond recording legitimately projects as 00:00.
        # Its exact duration is already durable and cannot be promoted to a
        # positive whole second. Older results only have normalized units.
        stage = bundle.stage_result
        duration_ms = stage.evidence.get("sourceMediaDurationMs")
        if duration_ms is None:
            duration_ms = max((unit.end_ms for unit in stage.units), default=0)
        if type(duration_ms) is int and 0 < duration_ms < 1000:
            return True
        return await self._promote_completed_artifact_duration(rec, bundle, artifact)

    async def _startup_provider_result(self, job: JobRecord) -> RecoveryBundle | None:
        """Verify the exact binding or find a single matching stage after an interrupted bind."""
        attempt_id = job.provider_result_attempt_id
        if attempt_id:
            try:
                bundle = await self._provider_result_bundle_for_attempt_async(attempt_id)
            except sqlite3.OperationalError:
                raise
            except Exception as exc:
                _wa().logger.warning(
                    "Bound provider result could not be reconciled (error_type={})", type(exc).__name__
                )
                return None
            if bundle.attempt.id != attempt_id:
                return None
            candidates = (bundle,)
        elif job.payload.get("providerResultAttemptId"):
            # A malformed binding is not permission to choose a different result.
            return None
        else:
            candidates = await asyncio.to_thread(
                self._transcript_artifacts.recoverable_provider_results_for_transcript,
                job.transcript_id,
            )
        matches = [
            candidate
            for candidate in candidates
            if candidate.attempt.transcript_id == job.transcript_id
            and self._persisted_job_route_matches_bundle(job.payload.get("executionRoute"), candidate)
        ]
        if len(matches) != 1 or matches[0].attempt.state not in {
            AttemptState.PROVIDER_RESULT_READY,
            AttemptState.DIARIZING,
            AttemptState.CANONICALIZING,
            AttemptState.COMMITTING,
            AttemptState.COMPLETED,
        }:
            return None
        return matches[0]

    async def _reconcile_running_provider_outcomes(
        self,
        *,
        limit: int,
        eligible_job_ids: frozenset[str],
        deferred_attempts: dict[str, _DeferredProviderCheck] | None = None,
    ) -> int:
        """Recover durable results and fail unknown remote outcomes without replay."""

        batch_limit = max(1, int(limit))
        reconciled = 0
        while eligible_job_ids:
            jobs = await asyncio.to_thread(
                self._job_store.list_running_provider_outcomes,
                limit=batch_limit,
                eligible_job_ids=eligible_job_ids,
            )
            if not jobs:
                break
            # A failed terminal write can leave a row RUNNING. Never read
            # that row again under this scan's lock, even on the next page.
            eligible_job_ids = eligible_job_ids.difference(job.id for job in jobs)
            for job in jobs:
                # Another controller may already own a newer attempt to
                # finish the same paid result. A delayed check cannot take it.
                revision = self._startup_running_snapshot.revisions.get(job.id)
                if revision is not None and revision != (job.attempts, job.updated_at, job.provider_request_state):
                    continue
                checks = self._startup_provider_checks
                check = checks.get(job.id) if checks is not None else None
                if checks is not None and (check is None or not check.matches(job)):
                    continue
                persisted = await asyncio.to_thread(
                    _wa().db.get_transcript,
                    job.transcript_id,
                )
                persisted_status = (
                    str(persisted.get("status") or "").strip().lower() if isinstance(persisted, dict) else ""
                )
                if check is not None and check.duration_only and persisted_status not in {"completed", "stopped"}:
                    # A missing read must not turn a local duration repair
                    # into permission to requeue work or fail a new parent.
                    if persisted is None and deferred_attempts is not None:
                        deferred_attempts[job.id] = check
                    continue
                if isinstance(persisted, dict) and persisted_status in {"completed", "stopped"}:
                    rec = self._record_from_persisted_data(persisted)
                    if rec.type == "file" and not rec.source_url:
                        rec.source_url = str(job.payload.get("path", "") or "")
                    if (
                        persisted_status == "completed"
                        and _wa()._resolved_media_duration_seconds(None, rec.duration) < 1.0
                        and job.provider_result_attempt_id
                    ):
                        try:
                            repaired = await self._repair_startup_artifact_duration(rec, job)
                        except Exception as exc:
                            repaired = False
                            _wa().logger.warning(
                                "Completed provider-result duration repair failed for {} (error_type={})",
                                rec.id,
                                type(exc).__name__,
                            )
                        if not repaired:
                            if deferred_attempts is not None:
                                deferred_attempts[job.id] = _DeferredProviderCheck.for_job(job, duration_only=True)
                            continue
                    self._add_to_history(rec)
                    self._job_ids_by_transcript[rec.id] = job.id
                    outcome = await self._reconcile_terminal_job_projection(
                        rec,
                        job,
                        cleanup_reason="startup_terminal_reconciled",
                    )
                    # Incomplete terminal projections already own an exact-ID retry.
                    if outcome == _BackgroundCleanupOutcome.COMPLETE:
                        reconciled += 1
                    continue

                try:
                    bundle = await self._startup_provider_result(job)
                    if bundle is not None:
                        queued = await asyncio.to_thread(
                            self._job_store.queue_provider_result_recovery,
                            job.id,
                            expected_job=job,
                            bind_attempt_id=None if job.provider_result_attempt_id else bundle.attempt.id,
                            retry_at=(bundle.attempt.lease_expires_at if bundle.attempt.lease_owner else ""),
                        )
                        if queued:
                            reconciled += 1
                        # A lost queue claim cannot authorize a failure.
                        continue

                    # A peer may have just bound or completed the stage.
                    # Reserve the exact failure before changing any history.
                    failed = await asyncio.to_thread(
                        self._job_store.fail_unknown_provider_outcome,
                        job,
                        last_error=(
                            str(persisted.get("step") or "Failed")
                            if isinstance(persisted, dict) and persisted_status == "failed"
                            else _UNKNOWN_PROVIDER_OUTCOME
                        ),
                    )
                    if failed is None:
                        continue
                    job = failed
                except sqlite3.OperationalError as exc:
                    # Retry local verification with startup backoff. An unreadable
                    # result is not evidence that the remote request failed.
                    if deferred_attempts is not None:
                        deferred_attempts[job.id] = _DeferredProviderCheck.for_job(job, duration_only=False)
                    _wa().logger.warning("Provider outcome reconciliation deferred (error_type={})", type(exc).__name__)
                    continue
                if isinstance(persisted, dict) and persisted_status == "failed":
                    rec = self._record_from_persisted_data(persisted)
                    if rec.type == "file" and not rec.source_url:
                        rec.source_url = str(job.payload.get("path", "") or "")
                    self._add_to_history(rec)
                    self._job_ids_by_transcript[rec.id] = job.id
                    outcome = await self._reconcile_terminal_job_projection(
                        rec,
                        job,
                        cleanup_reason="startup_terminal_reconciled",
                    )
                    if outcome == _BackgroundCleanupOutcome.COMPLETE:
                        reconciled += 1
                    continue
                history_rec = self._get_history_record(job.transcript_id)
                if history_rec is None:
                    history_rec = self._build_processing_record_from_job(job)
                    self._add_to_history(history_rec)
                self._remember_job_id(history_rec.id, job.id)
                await self._fail_resumed_job(history_rec, _UNKNOWN_PROVIDER_OUTCOME)
                reconciled += 1
        return reconciled

    @staticmethod
    def _job_type_matches_record(job: JobRecord, rec: TranscriptRecord) -> bool:
        return (job.job_type == JobType.FILE and rec.type == "file") or (
            job.job_type == JobType.YOUTUBE and rec.type == "youtube"
        )

    def _rearm_uncertain_job_reconciliation(self, transcript_id: str) -> None:
        attempt = min(10, self._uncertain_job_reconcile_attempts.get(transcript_id, 0) + 1)
        self._uncertain_job_reconcile_attempts[transcript_id] = attempt
        delay_seconds = min(
            self._job_retry_max_seconds,
            max(0.1, self._job_retry_base_seconds * (2 ** (attempt - 1))),
        )
        try:
            self._schedule_retry_scan(delay_seconds)
        except Exception:
            _wa().logger.exception(
                "Failed to re-arm uncertain job reconciliation for transcript {}",
                transcript_id,
            )

    async def _rollback_unqueued_parent(self, rec: TranscriptRecord) -> None:
        """Only for a failed or cancelled admission with no committed job."""
        removed, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(_delete_abandoned_parent, rec.id)
        )
        if not removed:
            # The normal resume lane rechecks this exact job before cleanup.
            # Other controllers may still be admitting unrelated Queued rows.
            self._startup_orphan_admissions.setdefault(rec.id, rec)
            self._schedule_retry_scan(self._job_retry_base_seconds)
        if pending_cancel is not None:
            raise pending_cancel

    def _cleanup_startup_parent(self, rec: TranscriptRecord) -> _BackgroundCleanupOutcome:
        """Recover a crash between the provisional parent save and enqueue."""
        if not rec.created_at or not rec.updated_at:
            return _BackgroundCleanupOutcome.DURABLE_PENDING

        def locate() -> tuple[Path | None, _OrphanUpload | None]:
            if rec.type == "youtube":
                return None, None
            # Both upload conventions embed the exact transcript ID.
            if not re.fullmatch(r"[a-f0-9]{32}", rec.id):
                raise ValueError("Invalid upload ID")
            regular = self.file_upload_root / rec.id
            podcast = self.file_upload_root / f"podcast-{rec.id}"
            upload = _inspect_orphan_upload(regular, rec)
            episode = _inspect_orphan_upload(podcast, rec)
            if upload is not None and episode is not None:
                raise ValueError("Multiple upload workspaces")
            return (podcast, episode) if episode is not None else (regular, upload)

        db = _wa().db
        try:
            directory, upload = locate()
            if directory is not None and rec.source_url and Path(rec.source_url).parent != directory:
                return _BackgroundCleanupOutcome.DURABLE_PENDING
            if upload and upload.source and rec.source_url and Path(rec.source_url) != upload.source:
                return _BackgroundCleanupOutcome.DURABLE_PENDING
            # Use the same thread-local history connection as the final
            # parent delete. No other writer can adopt the path in between.
            with self._job_store.guard_orphan_upload(
                rec.id,
                history_path=db._DB_PATH,
                history=db._get_connection(),
                created_at=rec.created_at,
                updated_at=rec.updated_at,
                title=rec.title,
                source_url=rec.source_url,
                workspace_exists=upload is not None,
                job_type=JobType(rec.type),
            ) as owned:
                if not owned:
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
                if directory is not None and upload is not None:
                    # A second job may address this plain directory through a
                    # different upload ID. Inspect links without following them.
                    with os.scandir(directory.parent) as siblings:
                        for item in siblings:
                            if (item.is_symlink() or item.is_junction()) and rec.id in os.readlink(item.path).lower():
                                return _BackgroundCleanupOutcome.DURABLE_PENDING
                if (directory, upload) != locate():
                    return _BackgroundCleanupOutcome.DURABLE_PENDING
                if directory is not None and upload is not None:
                    if upload.source is not None:
                        upload.source.unlink()
                    directory.rmdir()
                if not _delete_abandoned_parent(rec.id):
                    return _BackgroundCleanupOutcome.FAILED
        except ValueError:
            # Leave ambiguous evidence intact, without repeatedly waking the
            # scheduler for a path it is never authorized to remove.
            return _BackgroundCleanupOutcome.DURABLE_PENDING
        except Exception as exc:
            _wa().logger.warning("Interrupted admission cleanup deferred (error_type={})", type(exc).__name__)
            return _BackgroundCleanupOutcome.FAILED
        return _BackgroundCleanupOutcome.COMPLETE

    async def _cleanup_abandoned_background_admission(
        self,
        rec: TranscriptRecord,
        *,
        expected_job_id: str | None,
        reason: str,
    ) -> _BackgroundCleanupOutcome:
        """Remove every projection of an admission proven to have no job."""

        startup = reason == "startup_orphan"
        if startup and (
            rec.status != "processing"
            or rec.step != "Queued"
            or rec.id in self._job_ids_by_transcript
            or rec.id in self._running_tasks
            or rec.id in self._uncertain_job_commits
        ):
            return _BackgroundCleanupOutcome.DURABLE_PENDING
        if startup and (rec.type == "youtube" or not rec.source_url or re.fullmatch(r"[a-f0-9]{32}", rec.id)):
            outcome = await to_thread_cancellation_barrier(self._cleanup_startup_parent, rec)
            if outcome != _BackgroundCleanupOutcome.COMPLETE:
                return outcome
        else:
            # Legacy explicit-path uploads do not use the SQLite workspace guard.
            if startup and await asyncio.to_thread(self._job_store.get, rec.id) is not None:
                return _BackgroundCleanupOutcome.DURABLE_PENDING
            source_cleanup = await self._cleanup_terminal_file_source(rec, reason=reason)
            if source_cleanup != _BackgroundCleanupOutcome.COMPLETE:
                return source_cleanup
            if not await to_thread_cancellation_barrier(_delete_abandoned_parent, rec.id):
                return _BackgroundCleanupOutcome.FAILED
        self._remove_from_history(rec.id)
        if expected_job_id is None or self._job_ids_by_transcript.get(rec.id) == expected_job_id:
            self._job_ids_by_transcript.pop(rec.id, None)
        if expected_job_id is None or self._uncertain_job_commits.get(rec.id) == expected_job_id:
            self._uncertain_job_commits.pop(rec.id, None)
        self._uncertain_job_reconcile_attempts.pop(rec.id, None)
        self._scheduled_frozen_routes.pop(rec.id, None)
        try:
            await self._broadcast_history_updated(record=rec, reason="admission_abandoned")
        except Exception:
            _wa().logger.exception(
                "Failed to broadcast abandoned background admission {}",
                rec.id,
            )
        return _BackgroundCleanupOutcome.COMPLETE

    async def _is_current_admission(self, job: JobRecord) -> bool:
        """A delayed enqueue receipt can predate a deletion or a peer's successful claim."""
        current = await asyncio.to_thread(self._job_store.get_by_transcript_id, job.transcript_id)
        return bool(
            current
            and current.id == job.id
            and current.status == JobStatus.QUEUED
            and current.attempts == job.attempts
            and current.updated_at == job.updated_at
        )

    async def _adopt_exact_uncertain_job(
        self,
        job: JobRecord,
    ) -> _BackgroundCleanupOutcome | None:
        """Adopt and schedule one exact row after an ambiguous enqueue return."""

        rec = self._get_history_record(job.transcript_id)
        if rec is None:
            persisted = await asyncio.to_thread(_wa().db.get_transcript, job.transcript_id)
            rec = (
                self._record_from_persisted_data(persisted)
                if isinstance(persisted, dict)
                else self._build_processing_record_from_job(job)
            )
            if rec.type == "file" and not rec.source_url:
                rec.source_url = str(job.payload.get("path", "") or "")
            self._add_to_history(rec)
        if not self._job_type_matches_record(job, rec):
            raise TranscriptPersistenceError("Queued job type does not match its transcript admission")

        if rec.status == "processing" and rec.step == "Cancellation pending":
            # A failed stop response may leave neither store writable for one
            # scan. The retained exact-ID admission is still a cancellation
            # intent, never permission to start provider work.
            rec.status = "stopped"
            rec.step = "Stopped by user"
            rec.updated_at = _wa().datetime.now().isoformat()
            outcome = await self._reconcile_terminal_job_projection(
                rec,
                job,
                cleanup_reason="cancellation_reconciled",
            )
            if outcome == _BackgroundCleanupOutcome.FAILED:
                rec.status = "processing"
                rec.step = "Cancellation pending"
                rec.updated_at = _wa().datetime.now().isoformat()
            return outcome

        if job.status in {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELED} or rec.status in {
            "completed",
            "failed",
            "stopped",
        }:
            return await self._reconcile_terminal_job_projection(
                rec,
                job,
                cleanup_reason="terminal_reconciled",
            )

        # Never upsert a cached admission here. A peer can have finished or
        # deleted it. Each worker already ensures its parent after claiming.
        current = rec.id not in self._background_job_cancel_requests and await self._is_current_admission(job)
        if rec.id in self._background_job_cancel_requests:
            # A stop or delete waiting for this lock has not won the job.
            # Keep its exact ID for _cancel_cached_admission, which checks
            # the current owner even if the request arrived during the read.
            self._retain_uncertain_job_projection(rec.id, job.id)
            return None
        if not current:
            self._remove_from_history(rec.id)
            self._uncertain_job_commits.pop(rec.id, None)
            self._uncertain_job_reconcile_attempts.pop(rec.id, None)
            self._job_ids_by_transcript.pop(rec.id, None)
            self._schedule_retry_scan(0.0)
            return None
        self._remember_job_id(rec.id, job.id)
        if rec.status == "processing" and rec.id not in self._running_tasks:
            active_count = sum(not task.done() for task in self._running_tasks.values())
            if not job.is_due() or active_count >= self._job_concurrency_limit:
                # Without a runner there is no claim to invalidate this snapshot
                # if a peer wins. The normal queue scan will load it when due.
                self._remove_from_history(rec.id)
                self._job_ids_by_transcript.pop(rec.id, None)
            elif job.job_type == JobType.YOUTUBE:
                self._schedule_youtube_job(rec, resumed=True)
            else:
                file_path = Path(str(job.payload.get("path", "") or rec.source_url))
                self._schedule_file_job(rec, file_path, resumed=True)
        try:
            await self._broadcast_history_updated(record=self._get_history_record(rec.id), reason="job_reconciled")
        except Exception:
            _wa().logger.exception(
                "Failed to broadcast reconciled background job {}",
                job.id,
            )
        return None

    async def _reconcile_durable_terminal_projections(
        self,
        jobs: list[JobRecord],
    ) -> int:
        """Settle one keyset page without retaining poison rows in memory."""

        completed = 0
        pending_cancel: asyncio.CancelledError | None = None
        for job in jobs:
            self._job_ids_by_transcript[job.transcript_id] = job.id
            try:
                outcome, adoption_cancel = await await_with_delayed_cancellation(self._adopt_exact_uncertain_job(job))
                pending_cancel = adoption_cancel or pending_cancel
                if outcome == _BackgroundCleanupOutcome.COMPLETE:
                    completed += 1
            except asyncio.CancelledError as exc:
                pending_cancel = exc
            except Exception as exc:
                _wa().logger.warning(
                    "Durable terminal projection remains pending for {} (error_type={})",
                    job.transcript_id,
                    type(exc).__name__,
                )
            finally:
                if self._uncertain_job_commits.get(job.transcript_id) == job.id:
                    self._uncertain_job_commits.pop(job.transcript_id, None)
                    self._uncertain_job_reconcile_attempts.pop(job.transcript_id, None)
        if pending_cancel is not None:
            raise pending_cancel
        return completed

    async def _reconcile_uncertain_job_commits(self) -> frozenset[str]:
        """Resolve exact IDs without ever guessing whether enqueue committed."""

        reconciled: set[str] = set()
        pending_cancel: asyncio.CancelledError | None = None
        for transcript_id, job_id in tuple(self._uncertain_job_commits.items()):

            def read_exact_job(exact_job_id: str = job_id) -> tuple[JobRecord | None, Exception | None]:
                try:
                    return self._job_store.get(exact_job_id), None
                except Exception as exc:
                    return None, exc

            (job, read_error), read_cancel = await await_with_delayed_cancellation(asyncio.to_thread(read_exact_job))
            pending_cancel = read_cancel or pending_cancel
            if read_error is not None:
                _wa().logger.warning(
                    "Exact queued-job read remains unavailable for transcript {} (error_type={})",
                    transcript_id,
                    type(read_error).__name__,
                )
                self._rearm_uncertain_job_reconciliation(transcript_id)
                continue
            if job is None:
                rec = self._get_history_record(transcript_id)
                if rec is None:
                    persisted = await asyncio.to_thread(_wa().db.get_transcript, transcript_id)
                    if isinstance(persisted, dict):
                        rec = self._record_from_persisted_data(persisted)
                if rec is not None:
                    cleanup, cleanup_cancel = await await_with_delayed_cancellation(
                        self._cleanup_abandoned_background_admission(
                            rec,
                            expected_job_id=job_id,
                            reason="enqueue_not_committed",
                        )
                    )
                    pending_cancel = cleanup_cancel or pending_cancel
                    if cleanup == _BackgroundCleanupOutcome.FAILED:
                        self._rearm_uncertain_job_reconciliation(transcript_id)
                        continue
                else:
                    self._job_ids_by_transcript.pop(transcript_id, None)
                    self._uncertain_job_commits.pop(transcript_id, None)
                    self._uncertain_job_reconcile_attempts.pop(transcript_id, None)
                reconciled.add(transcript_id)
                continue
            if job.id != job_id or job.transcript_id != transcript_id:
                _wa().logger.error(
                    "Exact queued-job evidence does not match transcript {}",
                    transcript_id,
                )
                self._rearm_uncertain_job_reconciliation(transcript_id)
                continue
            try:
                _, adoption_cancel = await await_with_delayed_cancellation(self._adopt_exact_uncertain_job(job))
                pending_cancel = adoption_cancel or pending_cancel
            except asyncio.CancelledError as exc:
                pending_cancel = exc
            except Exception as exc:
                _wa().logger.warning(
                    "Exact queued job could not yet be adopted for transcript {} (error_type={})",
                    transcript_id,
                    type(exc).__name__,
                )
                self._rearm_uncertain_job_reconciliation(transcript_id)
                continue
            reconciled.add(transcript_id)
        if pending_cancel is not None:
            raise pending_cancel
        return frozenset(reconciled)

    async def _sweep_provisional_admission(self, rec: TranscriptRecord) -> _BackgroundCleanupOutcome:
        # Usually this is an ordinary queued job. Only open the admission
        # sidecar for a potential orphan. A live peer may commit between that
        # first read and our reservation. Cleanup rechecks ownership inside it.
        if await asyncio.to_thread(self._job_store.get_by_transcript_id, rec.id) is not None:
            return _BackgroundCleanupOutcome.DURABLE_PENDING
        async with self._background_admission_guard(rec.id) as reserved:
            if not reserved:
                return _BackgroundCleanupOutcome.FAILED
            return await self._cleanup_abandoned_background_admission(
                rec,
                expected_job_id=None,
                reason="startup_orphan",
            )

    async def _sweep_startup_background_admission_orphans(self, *, discover: bool) -> int:
        """Retry known rollbacks and deletions. Only discover unknown parents at startup."""

        if discover:
            for item in await asyncio.to_thread(_wa().db.load_interrupted_imports):
                rec = self._record_from_persisted_data(item)
                self._startup_orphan_admissions.setdefault(rec.id, rec)

        swept = 0
        for rec in tuple(self._startup_orphan_admissions.values()):
            if rec.step == "Deleting":
                self._mark_transcript_deleted(rec.id)
                result, pending_cancel = await await_with_delayed_cancellation(self._commit_transcript_deletion(rec))
                if result[0] == "persistence_error":
                    self._schedule_retry_scan(self._job_retry_base_seconds)
                    continue
                swept += 1
                if pending_cancel is not None:
                    raise pending_cancel
                continue
            try:
                cleanup = await self._sweep_provisional_admission(rec)
            except Exception as exc:
                _wa().logger.warning(
                    "Could not inspect pending admission {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                self._schedule_retry_scan(self._job_retry_base_seconds)
                continue
            if cleanup == _BackgroundCleanupOutcome.FAILED:
                self._schedule_retry_scan(self._job_retry_base_seconds)
                continue
            self._startup_orphan_admissions.pop(rec.id, None)
            if cleanup == _BackgroundCleanupOutcome.COMPLETE:
                swept += 1
        return swept

    def _back_off_blocked_recovery(self, transcript_id: str) -> None:
        """Isolate a poisoned row even when SQLite cannot store its retry deadline."""
        delay = max(1.0, self._job_retry_base_seconds)
        self._blocked_job_recovery[transcript_id] = self._loop.time() + delay
        self._schedule_retry_scan(delay)

    async def _defer_history_read(self, job: JobRecord, *, missing_parent: bool = False) -> None:
        try:
            await asyncio.to_thread(
                self._job_store.defer_pending_recovery,
                job,
                delay=self._job_retry_base_seconds,
                missing_parent=missing_parent,
            )
        except Exception as exc:
            _wa().logger.warning("Job recovery backoff is local only (error_type={})", type(exc).__name__)
            self._back_off_blocked_recovery(job.transcript_id)

    async def _recover_checkpoint_parent(self, job: JobRecord) -> TranscriptRecord | None:
        """Verify the durable parent even if this controller still has an older active copy."""
        try:
            persisted = await asyncio.to_thread(_wa().db.get_transcript, job.transcript_id)
            if persisted is None:
                # The public reader returns None on storage errors as well.
                absent = not await asyncio.to_thread(_wa().db.transcript_exists_or_raise, job.transcript_id)
                await self._defer_history_read(job, missing_parent=absent)
                return None
            rec = self._record_from_persisted_data(persisted)
            if not self._job_type_matches_record(job, rec) or rec.id != job.transcript_id:
                raise TranscriptPersistenceError("Checkpoint parent does not match job")
            # Only a still-open request for precisely this revision can reopen
            # it. The permanent history flag is not an authorization.
            if (
                rec.step != "Deleting"
                and job.resumes_parent(rec.status, rec.updated_at)
                and not await self._reopen_checkpoint_parent(rec, job.id)
            ):
                return None
            return rec
        except Exception as exc:
            _wa().logger.warning("Checkpoint parent recovery deferred (error_type={})", type(exc).__name__)
            await self._defer_history_read(job)
            return None

    async def resume_pending_jobs(
        self,
        *,
        limit: int = 25,
        recover_running: bool = False,
    ) -> int:
        async with update_admission_for(self).activity() as admitted, self._resume_jobs_lock:
            if not admitted:
                # The durable queue will be scanned by the next backend.
                return 0
            try:
                return await self._resume_pending_jobs_unlocked(
                    limit=limit,
                    recover_running=recover_running,
                )
            finally:
                # RUNNING repairs are absent from the queued-job deadline
                # index. Re-arm them after the ordinary scan (even at capacity).
                if self._startup_running_retry_at is not None and not self._shutting_down:
                    self._schedule_retry_scan(max(0.1, self._startup_running_retry_at - self._loop.time()))

    async def _resume_pending_jobs_unlocked(
        self,
        *,
        limit: int,
        recover_running: bool,
    ) -> int:
        await self._request_soniox_cleanup()
        if self._blocked_job_recovery:
            now = self._loop.time()
            self._blocked_job_recovery = {
                key: until for key, until in self._blocked_job_recovery.items() if until > now
            }
            if self._blocked_job_recovery:
                self._schedule_retry_scan(min(self._blocked_job_recovery.values()) - now)
        await self._retry_persisted_cancellations()
        projection_limit = max(100, int(limit))
        projection_cursor = self._terminal_projection_scan_cursor
        try:
            durable_projections = await asyncio.to_thread(
                self._job_store.list_terminal_projection_pending,
                limit=projection_limit,
                after_created_at=(projection_cursor[0] if projection_cursor else ""),
                after_id=(projection_cursor[1] if projection_cursor else ""),
            )
        except Exception as exc:
            _wa().logger.warning(
                "Could not list terminal job projections (error_type={})",
                type(exc).__name__,
            )
            durable_projections = []
            self._schedule_retry_scan(self._job_retry_base_seconds)
        if len(durable_projections) >= projection_limit:
            last_projection = durable_projections[-1]
            self._terminal_projection_scan_cursor = (
                last_projection.created_at,
                last_projection.id,
            )
        else:
            self._terminal_projection_scan_cursor = None
        terminal_projection_count = await self._reconcile_durable_terminal_projections(durable_projections)
        reconciled_uncertain_ids = await self._reconcile_uncertain_job_commits()
        startup_orphan_count = (
            await self._sweep_startup_background_admission_orphans(discover=recover_running)
            if recover_running or self._startup_orphan_admissions
            else 0
        )
        retry_at = self._startup_running_retry_at
        if recover_running or (retry_at is not None and self._loop.time() >= retry_at):
            # After a failed scan, a job may already run again in this process.
            startup_running_job_ids = self._startup_running_job_ids.difference(
                self._job_ids_by_transcript.get(transcript_id, "")
                for transcript_id, task in self._running_tasks.items()
                if not task.done()
            )
            deferred: dict[str, _DeferredProviderCheck] = {}
            try:
                provider_outcome_count = await self._reconcile_running_provider_outcomes(
                    limit=max(25, int(limit)),
                    eligible_job_ids=startup_running_job_ids,
                    deferred_attempts=deferred,
                )
                reset_count = 0
                if self._startup_provider_checks is None:
                    reset_count = await asyncio.to_thread(
                        self._job_store.reset_running_to_queued,
                        eligible_job_ids=self._startup_running_snapshot.restrict(startup_running_job_ids),
                    )
                # Shrink only after both mutations succeeded. Never discover
                # additional RUNNING jobs on a normal retry.
                self._startup_running_job_ids = frozenset(deferred)
                self._startup_running_snapshot = self._startup_running_snapshot.restrict(deferred)
                self._startup_provider_checks = deferred or None
            finally:
                if self._startup_running_job_ids:
                    self._startup_running_retry_attempt = min(10, self._startup_running_retry_attempt + 1)
                    self._startup_running_retry_at = self._loop.time() + self._retry_delay_seconds(
                        self._startup_running_retry_attempt
                    )
                else:
                    self._startup_running_retry_attempt = 0
                    self._startup_running_retry_at = None
        else:
            provider_outcome_count = 0
            reset_count = 0
        active_count = sum(not task.done() for task in self._running_tasks.values())
        available_slots = max(0, self._job_concurrency_limit - active_count)
        if available_slots <= 0:
            if durable_projections or projection_cursor is not None:
                self._schedule_retry_scan(0.0 if terminal_projection_count > 0 else self._job_retry_base_seconds)
            return 0
        query_limit = max(
            1,
            min(
                max(1, int(limit)),
                available_slots,
                self._job_concurrency_limit,
            ),
        )
        # A registered task can still have a queued row while its claim waits
        # for a writer. Snapshot owners before LIMIT, then recheck after the await.
        pending_jobs = await asyncio.to_thread(
            self._job_store.list_pending,
            limit=query_limit,
            excluded_transcript_ids=(
                *self._running_tasks,
                *self._uncertain_job_commits,
                *reconciled_uncertain_ids,
                *self._pending_retry_cancels,
                *self._background_job_cancel_requests,
                *self._blocked_job_recovery,
            ),
        )
        resumed_count = 0

        for job in pending_jobs:
            if (
                job.transcript_id in reconciled_uncertain_ids
                or job.transcript_id in self._uncertain_job_commits
                or job.transcript_id in self._running_tasks
            ):
                continue

            durable_local_recovery = job.has_durable_result
            rec = self._get_history_record(job.transcript_id)
            if job.payload.get("checkpointResumeRequested") is True:
                rec = await self._recover_checkpoint_parent(job)
                if rec is None:
                    continue
            elif rec is None:
                try:
                    persisted = await asyncio.to_thread(_wa().db.get_transcript, job.transcript_id)
                    if persisted is None and await asyncio.to_thread(
                        _wa().db.transcript_exists_or_raise, job.transcript_id
                    ):
                        raise TranscriptPersistenceError("Unverified transcript history")
                    if persisted and (
                        persisted.get("type") != job.job_type.value or persisted.get("step") == "Deleting"
                    ):
                        raise TranscriptPersistenceError("Invalid pending transcript identity")
                except Exception as exc:
                    _wa().logger.warning("Waiting for pending transcript history (error_type={})", type(exc).__name__)
                    await self._defer_history_read(job)
                    continue
                if persisted and (
                    durable_local_recovery or persisted.get("status") in {"completed", "failed", "stopped"}
                ):
                    rec = self._record_from_persisted_data(persisted)
            if (
                job.transcript_id in self._background_job_cancel_requests
                or job.transcript_id in self._pending_retry_cancels
            ):
                continue
            if rec is None:
                rec = self._build_processing_record_from_job(job)
            elif rec.status in {"completed", "failed", "stopped"}:
                if rec.status == "failed" and rec.step != "Deleting" and durable_local_recovery:
                    rec.status = "processing"
                    rec.step = "Queued (provider result recovery)"
                    rec.updated_at = _wa().datetime.now().isoformat()
                else:
                    self._remember_job_id(rec.id, job.id)
                    await self._reconcile_terminal_background_job(rec)
                    continue
            if self._get_history_record(rec.id) is not rec:
                self._add_to_history(rec)

            self._remember_job_id(rec.id, job.id)
            # A resumed attempt starts now. Do not make the UI count time while
            # Scriber was not running as active processing time.
            rec.reset_transcription_attempt()
            rec.processing_started_at = _wa().datetime.now().isoformat()

            if job.job_type == JobType.YOUTUBE:
                if not rec.source_url and not durable_local_recovery:
                    await self._fail_resumed_job(rec, "Missing source URL for resumed YouTube job.")
                    continue
                rec.step = "Queued (resumed)"
                rec.updated_at = _wa().datetime.now().isoformat()
                self._schedule_youtube_job(rec, resumed=True)
                resumed_count += 1
                continue

            file_path_raw = str(job.payload.get("path", "") or "").strip()
            if not file_path_raw and not durable_local_recovery:
                await self._fail_resumed_job(rec, "Missing source file path for resumed file transcription.")
                continue
            file_path = (
                Path(file_path_raw)
                if file_path_raw
                else self._downloads_dir / "files" / _wa()._safe_work_directory_component(rec.id) / "missing-source"
            )
            if not file_path.exists() and not durable_local_recovery:
                await self._fail_resumed_job(rec, "Source file is no longer available for resumed file transcription.")
                continue
            rec.source_url = str(file_path)
            rec.step = "Queued (resumed)"
            rec.updated_at = _wa().datetime.now().isoformat()
            self._schedule_file_job(rec, file_path, resumed=True)
            resumed_count += 1

        if startup_orphan_count or provider_outcome_count or reset_count or resumed_count:
            await self._broadcast_history_updated()
            _wa().logger.info(
                "Job resume startup scan: orphans={}, provider_outcomes={}, reset_running={}, resumed={}, pending={}",
                startup_orphan_count,
                provider_outcome_count,
                reset_count,
                resumed_count,
                len(pending_jobs),
            )
        if len(pending_jobs) >= query_limit:
            # The bounded scan may have left immediately due rows behind. Run
            # another scan after scheduled tasks are visible to the active cap.
            self._schedule_retry_scan(0.0)
        elif durable_projections or projection_cursor is not None:
            self._schedule_retry_scan(0.0 if terminal_projection_count > 0 else self._job_retry_base_seconds)
        else:
            await self._schedule_next_retry_scan_from_store()
        return resumed_count
