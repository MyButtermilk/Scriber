"""Terminal job reconciliation, source cleanup, uncertain commit adoption, and startup job resume."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable
from dataclasses import fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.api.transcript_routes import CancellationPersistenceUnavailable
from src.core.error_diagnostics import exception_diagnostics
from src.core.logging_setup import emit_event
from src.data.job_store import PROVIDER_REQUEST_RESULT_DURABLE, JobRecord, JobStatus, JobType
from src.data.transcript_artifact_store import AttemptState
from src.runtime.cancellation import await_with_delayed_cancellation
from src.transcript_artifacts import FrozenTranscriptionRoute
from src.web_api_models import TranscriptPersistenceError, TranscriptRecord, _BackgroundCleanupOutcome

if TYPE_CHECKING:
    from src.web_api import TranscriptDeleteStatus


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


class _WebApiJobsRecoveryMixin:
    """Terminal job reconciliation, source cleanup, uncertain commit adoption, and startup job resume."""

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
                source_path = Path(rec.source_url).expanduser().resolve()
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
            if authoritative.type == "file" and not authoritative.source_url:
                authoritative.source_url = str(exact_job.payload.get("path", "") or "")
            if not authoritative.processing_started_at:
                authoritative.processing_started_at = rec.processing_started_at
            prefer_captions = exact_job.payload.get("preferCaptions")
            if authoritative.type == "youtube" and isinstance(prefer_captions, bool):
                authoritative._youtube_prefer_captions = prefer_captions
            for record_field in fields(TranscriptRecord):
                setattr(rec, record_field.name, getattr(authoritative, record_field.name))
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
                rec.status = desired_parent_status
                rec.step = desired_parent_step
                rec.updated_at = _wa().datetime.now().isoformat()
                await self._transition_terminal_parent_to_db_async(rec)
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
        parent_projection_durable = not parent_projection_deferred and not parent_confirmed_absent
        if projection_write_required:
            updated = False
            try:
                updated = await asyncio.to_thread(
                    self._job_store.mark_terminal_projection_pending,
                    job_id,
                    status=desired_job_status,
                    last_error=("" if desired_job_status == JobStatus.COMPLETED else rec.step),
                )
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
            if (not updated and current is None) or current is None:
                self._retain_uncertain_job_projection(rec.id, job_id)
                return (
                    _BackgroundCleanupOutcome.DURABLE_PENDING
                    if parent_projection_durable
                    else _BackgroundCleanupOutcome.FAILED
                )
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
                )
            except Exception as exc:
                _wa().logger.warning(
                    "Could not acknowledge terminal projection {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                cleared = False
            if not cleared:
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
            if transcript_id:
                self._mark_source_assets_purge_pending(transcript_id)
            await _wa().remove_tree_if_exists(file_dir)
            if transcript_id:
                self._mark_source_assets_purged(transcript_id, reason=f"file_{reason}_task_released")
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
            if rec.status not in {"completed", "failed", "stopped"}:
                return _BackgroundCleanupOutcome.COMPLETE
            job_id = self._job_ids_by_transcript.get(rec.id)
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
                await self._save_transcript_to_db_async(
                    rec,
                    terminal_parent_transition=rec.status in {"failed", "stopped"},
                )
                self._retain_uncertain_job_projection(rec.id, job_id)
                return _BackgroundCleanupOutcome.FAILED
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
                if claimed is False:
                    return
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
                if claimed is False:
                    return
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
        default_seconds: float = 600.0,
    ) -> float:
        configured = self._timeout_seconds(env_key, default_seconds)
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

    async def _reconcile_running_provider_outcomes(
        self,
        *,
        limit: int,
        eligible_job_ids: frozenset[str],
    ) -> int:
        """Recover durable results and fail unknown remote outcomes without replay."""

        batch_limit = max(1, int(limit))
        reconciled = 0
        recoverable_states = {
            AttemptState.PROVIDER_RESULT_READY,
            AttemptState.DIARIZING,
            AttemptState.CANONICALIZING,
            AttemptState.COMMITTING,
            AttemptState.COMPLETED,
        }
        while True:
            jobs = await asyncio.to_thread(
                self._job_store.list_running_provider_outcomes,
                limit=batch_limit,
                eligible_job_ids=eligible_job_ids,
            )
            if not jobs:
                break
            for job in jobs:
                persisted = await asyncio.to_thread(
                    _wa().db.get_transcript,
                    job.transcript_id,
                )
                persisted_status = (
                    str(persisted.get("status") or "").strip().lower() if isinstance(persisted, dict) else ""
                )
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
                            bundle = await self._provider_result_bundle_for_attempt_async(
                                job.provider_result_attempt_id
                            )
                            persisted_route = job.payload.get("executionRoute")
                            head = await asyncio.to_thread(
                                self._transcript_artifacts.get_head,
                                rec.id,
                            )
                            artifact = (
                                await asyncio.to_thread(
                                    self._transcript_artifacts.get_artifact,
                                    head.artifact_id,
                                )
                                if head is not None
                                else None
                            )
                            if (
                                artifact is None
                                or artifact.attempt_id != bundle.attempt.id
                                or not self._persisted_job_route_matches_bundle(
                                    persisted_route,
                                    bundle,
                                )
                                or not await self._promote_completed_artifact_duration(
                                    rec,
                                    bundle,
                                    artifact,
                                )
                            ):
                                _wa().logger.warning(
                                    "Completed provider-result duration repair remains pending for {}",
                                    rec.id,
                                )
                                return reconciled
                        except Exception as exc:
                            _wa().logger.warning(
                                "Completed provider-result duration repair failed for {} (error_type={})",
                                rec.id,
                                type(exc).__name__,
                            )
                            return reconciled
                    self._add_to_history(rec)
                    self._job_ids_by_transcript[rec.id] = job.id
                    outcome = await self._reconcile_terminal_job_projection(
                        rec,
                        job,
                        cleanup_reason="startup_terminal_reconciled",
                    )
                    if outcome == _BackgroundCleanupOutcome.FAILED:
                        return reconciled
                    reconciled += 1
                    continue

                bound_attempt_id = job.provider_result_attempt_id
                if not bound_attempt_id:
                    candidates = await asyncio.to_thread(
                        self._transcript_artifacts.recoverable_provider_results_for_transcript,
                        job.transcript_id,
                    )
                    matching_candidates = [
                        candidate
                        for candidate in candidates
                        if self._persisted_job_route_matches_bundle(
                            job.payload.get("executionRoute"),
                            candidate,
                        )
                    ]
                    if len(matching_candidates) == 1:
                        candidate = matching_candidates[0]
                        repaired = await asyncio.to_thread(
                            self._job_store.mark_provider_result_durable,
                            job.id,
                            attempt_id=candidate.attempt.id,
                        )
                        if repaired:
                            bound_attempt_id = candidate.attempt.id
                            repaired_job = await asyncio.to_thread(
                                self._job_store.get,
                                job.id,
                            )
                            if repaired_job is not None:
                                job = repaired_job
                bound_bundle = None
                if bound_attempt_id:
                    try:
                        bound_bundle = await self._provider_result_bundle_for_attempt_async(bound_attempt_id)
                    except Exception as bundle_exc:
                        _wa().logger.warning(
                            "Bound provider result could not be reconciled for {}: {}",
                            job.transcript_id,
                            type(bundle_exc).__name__,
                        )
                if (
                    job is not None
                    and bound_bundle is not None
                    and bound_bundle.attempt.transcript_id == job.transcript_id
                    and self._persisted_job_route_matches_bundle(
                        job.payload.get("executionRoute"),
                        bound_bundle,
                    )
                    and bound_bundle.attempt.state in recoverable_states
                ):
                    queued = await asyncio.to_thread(
                        self._job_store.queue_provider_result_recovery,
                        job.id,
                        retry_at=(bound_bundle.attempt.lease_expires_at if bound_bundle.attempt.lease_owner else ""),
                    )
                    if queued:
                        reconciled += 1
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
                    if outcome == _BackgroundCleanupOutcome.FAILED:
                        return reconciled
                    reconciled += 1
                    continue
                history_rec = self._get_history_record(job.transcript_id)
                if history_rec is None:
                    history_rec = self._build_processing_record_from_job(job)
                    self._add_to_history(history_rec)
                self._remember_job_id(history_rec.id, job.id)
                await self._fail_resumed_job(
                    history_rec,
                    "The provider request outcome is unknown after restart; "
                    "automatic replay was disabled to avoid duplicate provider work.",
                )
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

    async def _cleanup_abandoned_background_admission(
        self,
        rec: TranscriptRecord,
        *,
        expected_job_id: str | None,
        reason: str,
    ) -> _BackgroundCleanupOutcome:
        """Remove every projection of an admission proven to have no job."""

        source_cleanup = await self._cleanup_terminal_file_source(rec, reason=reason)
        if source_cleanup == _BackgroundCleanupOutcome.FAILED:
            return source_cleanup
        if not await asyncio.to_thread(_delete_abandoned_parent, rec.id):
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

        if rec.status == "processing" and (
            rec.step == "Cancellation pending" or rec.id in self._background_job_cancel_requests
        ):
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

        # The parent normally predates enqueue. Reasserting it here makes a
        # matching exact row self-healing after a partially migrated build.
        await self._ensure_artifact_transcript_row(rec)
        self._remember_job_id(rec.id, job.id)
        try:
            await self._broadcast_history_updated(record=rec, reason="job_reconciled")
        except Exception:
            _wa().logger.exception(
                "Failed to broadcast reconciled background job {}",
                job.id,
            )
        if (
            job.status == JobStatus.QUEUED
            and rec.status == "processing"
            and rec.id not in self._background_job_cancel_requests
        ):
            if job.job_type == JobType.YOUTUBE:
                self._schedule_youtube_job(rec, resumed=True)
            else:
                file_path = Path(str(job.payload.get("path", "") or rec.source_url))
                self._schedule_file_job(rec, file_path, resumed=True)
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

    async def _sweep_startup_background_admission_orphans(self, *, discover: bool) -> int:
        """Retry known rollbacks and deletions. Only discover unknown parents at startup."""

        if discover:
            for transcript_type in ("file", "youtube"):
                offset = 0
                while True:
                    page = await asyncio.to_thread(
                        _wa().db.load_transcript_metadata_page,
                        transcript_type=transcript_type,
                        offset=offset,
                        limit=100,
                        include_incomplete=True,
                    )
                    items = list(page.get("items", [])) if isinstance(page, dict) else []
                    for item in items:
                        if isinstance(item, dict) and (
                            (
                                str(item.get("status", "")).lower() == "processing"
                                and str(item.get("step", "")).startswith("Queued")
                            )
                            or str(item.get("step", "")) == "Deleting"
                        ):
                            rec = self._record_from_persisted_data(item)
                            self._startup_orphan_admissions.setdefault(rec.id, rec)
                    if not items or not bool(page.get("hasMore")):
                        break
                    offset += len(items)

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
                job = await asyncio.to_thread(
                    self._job_store.get_by_transcript_id,
                    rec.id,
                )
            except Exception as exc:
                _wa().logger.warning(
                    "Could not inspect pending admission {} (error_type={})",
                    rec.id,
                    type(exc).__name__,
                )
                self._schedule_retry_scan(self._job_retry_base_seconds)
                continue
            if job is not None:
                self._startup_orphan_admissions.pop(rec.id, None)
                continue
            cleanup = await self._cleanup_abandoned_background_admission(
                rec,
                expected_job_id=None,
                reason="startup_orphan",
            )
            if cleanup == _BackgroundCleanupOutcome.FAILED:
                self._schedule_retry_scan(self._job_retry_base_seconds)
                continue
            self._startup_orphan_admissions.pop(rec.id, None)
            swept += 1
        return swept

    async def resume_pending_jobs(
        self,
        *,
        limit: int = 25,
        recover_running: bool = False,
    ) -> int:
        async with self._resume_jobs_lock:
            return await self._resume_pending_jobs_unlocked(
                limit=limit,
                recover_running=recover_running,
            )

    async def _resume_pending_jobs_unlocked(
        self,
        *,
        limit: int,
        recover_running: bool,
    ) -> int:
        await self._request_soniox_cleanup()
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
        startup_running_job_ids = self._startup_running_job_ids if recover_running else frozenset()
        if recover_running:
            # After a failed scan, a job may already run again in this process.
            startup_running_job_ids -= {
                self._job_ids_by_transcript.get(transcript_id, "")
                for transcript_id, task in self._running_tasks.items()
                if not task.done()
            }
            provider_outcome_count = await self._reconcile_running_provider_outcomes(
                limit=max(25, int(limit)),
                eligible_job_ids=startup_running_job_ids,
            )
            reset_count = await asyncio.to_thread(
                self._job_store.reset_running_to_queued,
                eligible_job_ids=startup_running_job_ids,
            )
            # Clear only after both startup mutations succeeded. A failed scan
            # can then be retried without ever widening the allowlist.
            self._startup_running_job_ids = frozenset()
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
        pending_jobs = await asyncio.to_thread(
            self._job_store.list_pending,
            limit=query_limit,
        )
        resumed_count = 0

        for job in pending_jobs:
            if (
                job.transcript_id in reconciled_uncertain_ids
                or job.transcript_id in self._uncertain_job_commits
                or job.transcript_id in self._running_tasks
            ):
                continue

            durable_local_recovery = bool(
                job.provider_request_state == PROVIDER_REQUEST_RESULT_DURABLE
                and job.provider_request_attempt == job.attempts
                and job.provider_result_attempt_id
            )
            checkpoint_resume = job.payload.get("checkpointResumeRequested") is True
            explicit_or_local_recovery = durable_local_recovery or checkpoint_resume

            rec = self._get_history_record(job.transcript_id)
            if rec is None:
                persisted = await asyncio.to_thread(_wa().db.get_transcript, job.transcript_id)
                persisted_status = (
                    str(persisted.get("status") or "").strip().lower() if isinstance(persisted, dict) else ""
                )
                if persisted and (
                    persisted_status == "completed"
                    or (persisted_status == "stopped" and not explicit_or_local_recovery)
                    or (persisted_status == "failed" and not explicit_or_local_recovery)
                ):
                    rec = self._record_from_persisted_data(persisted)
                    self._remember_job_id(rec.id, job.id)
                    await self._reconcile_terminal_background_job(rec)
                    continue
                if persisted and explicit_or_local_recovery:
                    rec = self._record_from_persisted_data(persisted)
                    rec.status = "processing"
                    rec.step = "Queued (provider result recovery)"
                    rec.updated_at = _wa().datetime.now().isoformat()
                    self._add_to_history(rec)
            if rec and (
                rec.status == "completed" or (rec.status in ("failed", "stopped") and not explicit_or_local_recovery)
            ):
                self._remember_job_id(rec.id, job.id)
                await self._reconcile_terminal_background_job(rec)
                continue
            if rec is None:
                rec = self._build_processing_record_from_job(job)
                self._add_to_history(rec)
            elif explicit_or_local_recovery and rec.status in ("failed", "stopped"):
                rec.status = "processing"
                rec.step = "Queued (provider result recovery)"
                rec.updated_at = _wa().datetime.now().isoformat()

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
