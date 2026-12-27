"""Background job registry, checkpointing, frozen provider routes, and retry scheduling."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import re
import sqlite3
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import Any

from src.audio_prepare import PreparedProviderAudio
from src.core.error_taxonomy import classify_error_message, is_retryable
from src.core.logging_setup import emit_event
from src.core.provider_audio_formats import (
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    speechmatics_batch_endpoint_is_custom,
    speechmatics_realtime_base_url,
    speechmatics_realtime_endpoint_is_custom,
)
from src.core.provider_errors import ProviderTransportError, provider_user_error
from src.data.job_store import (
    PROVIDER_REQUEST_MAY_BE_COMMITTED,
    PROVIDER_REQUEST_RESULT_DURABLE,
    JobClaimLost,
    JobRecord,
    JobStatus,
    JobType,
)
from src.data.transcript_artifact_store import AttemptState, CanonicalArtifact, RecoveryBundle
from src.data.transcription_part_store import DurableTranscriptionCheckpoint
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.provider_http import ProviderRequestAcceptanceUnknown
from src.soniox_region import normalize_soniox_region, soniox_rest_api_base_url
from src.transcript_artifacts import FrozenTranscriptionRoute, freeze_provider_route
from src.web_api_models import (
    TranscriptPersistenceError,
    TranscriptRecord,
    _BackgroundCleanupOutcome,
    _BackgroundJobEnqueueResult,
)


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _UnverifiedClaim(TranscriptPersistenceError):
    """A claim read or write failed before this runner could prove ownership."""


# One empty sidecar per history, including when the queue lives in a separate
# database. Never unlink the file: another process may already have it open.
# POSIX record locks belong to the process, and closing ANY descriptor for the
# same file drops them all. Share one descriptor until the last local release.
_admission_files: dict[Path, tuple[int, set[int]]] = {}
_admission_mutex = threading.Lock()


def _lock_admission_byte(fd: int, slot: int, *, acquire: bool) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, slot, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if acquire else fcntl.LOCK_UN, 1, slot)


def _reserve_admission(history: Path, transcript_id: str) -> Callable[[], None] | None:
    """Try one kernel-owned lock. A crash releases it without an age limit."""
    history = history.resolve()
    path = history.with_name(f"{history.name}.admissions.lock")
    # Byte-range locks work beyond EOF. A hash collision only denies the
    # reservation, never ownership of someone else's parent or upload.
    digest = hashlib.sha256(transcript_id.casefold().encode()).digest()
    slot = int.from_bytes(digest[:4], "big") & 0x7FFFFFFF
    with _admission_mutex:
        if path not in _admission_files:
            _admission_files[path] = (os.open(path, os.O_CREAT | os.O_RDWR, 0o600), set())
        fd, held = _admission_files[path]
        if slot in held:
            return None
        try:
            _lock_admission_byte(fd, slot, acquire=True)
        except OSError as exc:
            if not held:
                del _admission_files[path]
                os.close(fd)
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                return None
            raise
        held.add(slot)

    def release() -> None:
        with _admission_mutex:
            held.remove(slot)
            try:
                _lock_admission_byte(fd, slot, acquire=False)
            finally:
                if not held:
                    del _admission_files[path]
                    os.close(fd)

    return release


class _WebApiJobsRoutesMixin:
    """Background job registry, checkpointing, frozen provider routes, and retry scheduling."""

    def _emit_workflow_event(
        self,
        *,
        message: str,
        event: str,
        workflow: str,
        stage: str,
        level: str = "INFO",
        component: str = "web_api",
        session_id: str | None = None,
        record: TranscriptRecord | None = None,
        provider: str | None = None,
        duration_ms: int | float | None = None,
        outcome: str | None = None,
        milestone: bool = False,
        error_category: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        transcript_id = record.id if record else None
        trace_source = session_id or transcript_id
        job_id = self._job_ids_by_transcript.get(transcript_id or "") if transcript_id else None
        emit_event(
            _wa().logger.bind(component=component),
            message,
            level=level,
            event=event,
            workflow=workflow,
            stage=stage,
            trace_id=self._trace_id_for(trace_source),
            session_id=session_id,
            transcript_id=transcript_id,
            job_id=job_id,
            provider=provider,
            duration_ms=duration_ms,
            outcome=outcome,
            milestone=milestone,
            error_category=error_category,
            meta=meta,
        )

    def _register_task(self, transcript_id: str, task: asyncio.Task) -> None:
        """Register a background task for a transcript."""
        self._running_tasks[transcript_id] = task
        task.add_done_callback(lambda completed: self._unregister_task(transcript_id, completed))

    def _unregister_task(self, transcript_id: str, task: asyncio.Task) -> None:
        """Unregister a background task."""
        if self._running_tasks.get(transcript_id) is task:
            self._running_tasks.pop(transcript_id, None)
        try:
            if task.cancelled():
                return
            error = task.exception()
        except asyncio.CancelledError:
            return
        else:
            if error is not None:
                _wa().logger.opt(exception=error).error(
                    "Background transcription task crashed: {}",
                    transcript_id,
                )
        finally:
            if not self._shutting_down and not self._loop.is_closed():
                self._schedule_retry_scan(0.0)

    def _remember_job_id(self, transcript_id: str, job_id: str) -> None:
        if not transcript_id or not job_id:
            return
        self._uncertain_job_commits.pop(transcript_id, None)
        self._uncertain_job_reconcile_attempts.pop(transcript_id, None)
        self._job_ids_by_transcript.pop(transcript_id, None)
        self._scheduled_frozen_routes.pop(transcript_id, None)
        self._job_ids_by_transcript[transcript_id] = job_id
        while len(self._job_ids_by_transcript) > self._job_id_cache_limit:
            evict_id = next(
                (
                    candidate
                    for candidate in self._job_ids_by_transcript
                    if candidate != transcript_id and candidate not in self._running_tasks
                ),
                None,
            )
            if evict_id is None:
                break
            self._job_ids_by_transcript.pop(evict_id, None)

    def _summary_running(self, transcript_id: str) -> bool:
        owner = self._summary_tasks.get(transcript_id)
        return transcript_id in self._summary_reads or (owner is not None and not owner.done())

    def _register_summary_task(
        self, transcript_id: str, task: asyncio.Task, *, unregister_on_done: bool = True
    ) -> bool:
        """Register one in-flight summary request per transcript."""
        existing = self._summary_tasks.get(transcript_id)
        if existing is task:
            return True
        if existing is not None and not existing.done():
            return False
        self._summary_tasks[transcript_id] = task
        if unregister_on_done:
            task.add_done_callback(lambda completed: self._unregister_summary_task(transcript_id, completed))
        return True

    def _unregister_summary_task(self, transcript_id: str, task: asyncio.Task) -> None:
        if self._summary_tasks.get(transcript_id) is task:
            self._summary_tasks.pop(transcript_id, None)

    def _claim_auto_summary_task(
        self,
        rec: TranscriptRecord,
        content: str,
    ) -> asyncio.Task | None:
        """Reserve summary ownership before completed content is broadcast."""
        if not _wa().Config.AUTO_SUMMARIZE or not content.strip():
            return None
        task = asyncio.current_task()
        if task is None:
            _wa().logger.warning("Skipping auto-summary without an owning asyncio task: {}", rec.id)
            return None
        if not self._register_summary_task(rec.id, task, unregister_on_done=False):
            _wa().logger.info("Skipping duplicate auto-summary for transcript {}", rec.id)
            return None
        return task

    def _mark_transcript_deleted(self, transcript_id: str) -> None:
        self._deleted_transcript_ids.pop(transcript_id, None)
        self._deleted_transcript_ids[transcript_id] = None
        while len(self._deleted_transcript_ids) > _wa()._MAX_DELETED_TRANSCRIPT_TOMBSTONES:
            oldest = next(iter(self._deleted_transcript_ids))
            self._deleted_transcript_ids.pop(oldest, None)

    @asynccontextmanager
    async def _background_admission_guard(self, transcript_id: str) -> AsyncIterator[bool]:
        """Fence the provisional parent through enqueue or rollback against peer startup."""

        def reserve() -> Callable[[], None] | None:
            try:
                return _reserve_admission(_wa().db._DB_PATH, transcript_id)
            except OSError as exc:
                _wa().logger.warning("Could not reserve background admission (error_type={})", type(exc).__name__)
                return None

        release, pending_cancel = await await_with_delayed_cancellation(asyncio.to_thread(reserve))
        if release is None:
            # Report contention before cancellation. Otherwise a cancelling
            # File caller would remove the other owner's upload on its way out.
            try:
                yield False
            finally:
                if pending_cancel is not None:
                    raise pending_cancel
            return
        try:
            if pending_cancel is not None:
                raise pending_cancel
            yield True
        finally:
            # Unlock the empty file without yielding between publishing the
            # admission and giving up the controller's resume lock.
            try:
                release()
            except OSError as exc:
                _wa().logger.warning("Could not release background admission (error_type={})", type(exc).__name__)

    def _enqueue_background_job(
        self,
        rec: TranscriptRecord,
        *,
        job_id: str,
        job_type: JobType,
        payload: dict[str, Any],
    ) -> _BackgroundJobEnqueueResult:
        try:
            job = self._job_store.enqueue(
                transcript_id=rec.id,
                job_type=job_type,
                payload=payload,
                job_id=job_id,
            )
            if job.id != job_id:
                raise RuntimeError("Job store returned a different job identifier")
            return _BackgroundJobEnqueueResult(job_id, "committed")
        except Exception as exc:
            _wa().logger.error("Failed to persist queued job {} (error_type={})", rec.id, type(exc).__name__)
            try:
                persisted = self._job_store.get(job_id)
            except Exception as read_exc:
                _wa().logger.error(
                    "Could not resolve queued job commit state for transcript {} (error_type={})",
                    rec.id,
                    type(read_exc).__name__,
                )
                return _BackgroundJobEnqueueResult(job_id, "unknown")
            if persisted is None:
                return _BackgroundJobEnqueueResult(job_id, "not_committed")
            if persisted.transcript_id != rec.id or persisted.job_type != job_type:
                _wa().logger.error("Queued job commit evidence did not match transcript {}", rec.id)
                return _BackgroundJobEnqueueResult(job_id, "unknown")
            _wa().logger.warning("Adopting queued job {} after post-commit enqueue failure", job_id)
            return _BackgroundJobEnqueueResult(job_id, "committed")

    async def _enqueue_background_job_async(
        self,
        rec: TranscriptRecord,
        *,
        job_type: JobType,
        payload: dict[str, Any],
    ) -> str:
        # The transcript parent is the durable admission record. Reusing its
        # UUID makes the exact queue row recoverable after a process crash;
        # startup can distinguish a committed row from an abandoned parent
        # without relying on volatile in-memory state.
        reserved_job_id = rec.id
        outcome, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(
                self._enqueue_background_job,
                rec,
                job_id=reserved_job_id,
                job_type=job_type,
                payload=payload,
            )
        )
        if outcome.commit_state == "not_committed":
            if pending_cancel is not None:
                raise pending_cancel
            raise TranscriptPersistenceError("Failed to queue transcription job")

        self._remember_job_id(rec.id, outcome.job_id)
        if outcome.commit_state == "unknown":
            rec.admission_pending = True
            self._uncertain_job_commits[rec.id] = outcome.job_id
            self._uncertain_job_reconcile_attempts[rec.id] = 0
            if pending_cancel is not None:
                raise pending_cancel
            # Ownership is accepted even while the exact read is unavailable.
            # Returning the processing admission prevents a client retry from
            # creating duplicate provider work. The serialized reconciler will
            # either adopt this exact row or remove the abandoned admission.
            return outcome.job_id
        if pending_cancel is not None:
            raise pending_cancel
        return outcome.job_id

    def _set_job_running(self, transcript_id: str) -> tuple[str, int] | None:
        job_id = self._job_ids_by_transcript.get(transcript_id)
        if not job_id:
            raise TranscriptPersistenceError("Background job is missing persisted lifecycle state")
        claim = None

        def reserve(path: Path, conn: sqlite3.Connection, job: JobRecord) -> AbstractContextManager[bool]:
            # mark_running increments attempts once in this same transaction.
            # Reading it back after commit could instead observe the next owner.
            nonlocal claim
            claim = (job.id, job.attempts + 1)
            return _wa().db.dispatch_parent_guard(path, conn, job, transcript_id=transcript_id)

        try:
            updated = self._job_store.mark_running(job_id, dispatch_guard=reserve)
        except Exception as exc:
            _wa().logger.error("Failed to mark job running {} (error_type={})", transcript_id, type(exc).__name__)
            raise _UnverifiedClaim("Failed to start persisted transcription job") from exc
        if updated:
            return claim
        try:
            persisted = self._job_store.get(job_id)
        except Exception as exc:
            raise _UnverifiedClaim("Failed to verify persisted transcription job ownership") from exc
        if persisted is None:
            raise TranscriptPersistenceError("Background job lifecycle record no longer exists")
        if persisted.transcript_id != transcript_id:
            raise TranscriptPersistenceError("Background job lifecycle ownership does not match its transcript")
        # A competing owner, a new retry deadline or a terminal parent
        # invalidated this scheduling decision. Never rewrite its winner.
        return None

    async def _set_job_running_async(self, transcript_id: str) -> tuple[str, int] | None:
        try:
            claimed, pending_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(self._set_job_running, transcript_id)
            )
        except _UnverifiedClaim:
            # A failed claim is not ownership. Even a fresh read of RUNNING
            # cannot tell us whether we or another process claimed the job.
            self._back_off_blocked_recovery(transcript_id)
            claimed, pending_cancel = None, None
        if not claimed:
            # A losing controller must not serve a stale active row, nor
            # may a later delete use that row to cancel the winning runner.
            self._remove_from_history(transcript_id)
            self._job_ids_by_transcript.pop(transcript_id, None)
        elif pending_cancel is not None:
            rec = self._get_history_record(transcript_id)
            if rec is not None:
                rec._job_claim = claimed
            raise pending_cancel
        return claimed

    def _discard_job_claim(self, rec: TranscriptRecord) -> None:
        rec._job_claim_lost = True
        if self._get_history_record(rec.id) is rec:
            self._remove_from_history(rec.id)
            self._job_ids_by_transcript.pop(rec.id, None)

    def _job_claim_matches(self, rec: TranscriptRecord, job: JobRecord | None) -> bool:
        if rec._job_claim is None:
            return True
        if (
            job is not None
            and job.transcript_id == rec.id
            and job.status == JobStatus.RUNNING
            and rec._job_claim == (job.id, job.attempts)
        ):
            return True
        self._discard_job_claim(rec)
        return False

    async def _mark_job_provider_request_may_be_committed(
        self,
        rec: TranscriptRecord,
        *,
        provider: str,
    ) -> bool:
        """Persist the no-replay fence before remote audio can leave Scriber."""

        if str(provider or "").strip().lower() == "onnx_local":
            return False
        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            # Compatibility for focused internal tests and non-job helper
            # callers. Production schedulers have already crossed
            # ``_set_job_running_async``, which requires this mapping.
            return False
        updated = await asyncio.to_thread(
            self._job_store.mark_provider_request_may_be_committed,
            job_id,
        )
        if not updated:
            raise TranscriptPersistenceError("Could not persist the provider request acceptance boundary")
        return True

    def _file_checkpoint_job_id(self, rec: TranscriptRecord, route: FrozenTranscriptionRoute) -> str | None:
        if route.provider not in {"openrouter_stt", "azure_mai", "soniox", "soniox_async"}:
            return None
        return self._job_ids_by_transcript.get(rec.id)

    async def _file_transcription_checkpoint(
        self,
        rec: TranscriptRecord,
        source_path: Path,
        route: FrozenTranscriptionRoute,
        *,
        register_source: Callable[[DurableTranscriptionCheckpoint | None], Awaitable[str]] | None = None,
    ) -> DurableTranscriptionCheckpoint | None:
        job_id = self._file_checkpoint_job_id(rec, route)
        if not job_id:
            if register_source is not None:
                await register_source(None)
            return None
        from src.data.transcription_part_store import source_sha256

        def source_version() -> tuple[int, ...]:
            stat = source_path.stat()
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

        def prepare_checkpoint() -> tuple[DurableTranscriptionCheckpoint, tuple[int, ...]]:
            # Always hash the actual job source, including for retries and resume.
            # Metadata can detect a concurrent change, never authorize skipping a read.
            before = source_version()
            digest = source_sha256(source_path)
            checkpoint = self._job_store.transcription_checkpoint(
                job_id,
                source_digest=digest,
                source_path=source_path,
                execution_route={
                    "provider": route.provider,
                    "diarization_mode": route.diarization_mode,
                    **route.execution_route(),
                },
            )
            if source_version() != before:
                raise TranscriptPersistenceError("Transcription source changed during verification")
            return checkpoint, before

        checkpoint, before = await to_thread_cancellation_barrier(prepare_checkpoint)
        if register_source is not None:
            await register_source(checkpoint)
            if source_version() != before:
                raise TranscriptPersistenceError("Transcription source changed during asset registration")
        return checkpoint

    async def _retain_checkpoint_source(self, rec: TranscriptRecord) -> bool:
        if rec.status not in {"failed", "stopped"}:
            return False
        job_id = self._job_ids_by_transcript.get(rec.id)
        return bool(job_id and await asyncio.to_thread(self._job_store.has_transcription_checkpoint, job_id))

    async def _reopen_checkpoint_parent(self, rec: TranscriptRecord, job_id: str) -> bool:
        previous_status, previous_updated_at = rec.status, rec.updated_at
        rec.reset_transcription_attempt()
        rec.status = "processing"
        rec.step = "Queued (resume missing parts)"
        rec.updated_at = _wa().datetime.now().isoformat()
        async with self._transcript_persistence_lock(rec.id):
            return await to_thread_cancellation_barrier(
                self._job_store.project_checkpoint_resume,
                job_id,
                transcript_id=rec.id,
                kind=rec.type,
                previous_status=previous_status,
                previous_updated_at=previous_updated_at,
                save_parent=partial(
                    _wa().db.reopen_checkpoint_parent,
                    record=rec.to_public(include_content=True),
                    previous_status=previous_status,
                    previous_updated_at=previous_updated_at,
                ),
            )

    async def resume_checkpointed_transcription(self, transcript_id: str, *, check_duplicates: bool = False) -> bool:
        """Explicitly resume one failed job without replaying any unknown request."""
        from src.data.transcription_part_store import source_sha256

        async with self._resume_jobs_lock:
            if (
                transcript_id in self._running_tasks
                or transcript_id in self._deleted_transcript_ids
                or transcript_id in self._deleting_transcript_ids
            ):
                return False
            job = await asyncio.to_thread(self._job_store.get_by_transcript_id, transcript_id)
            if job is None or job.status not in {JobStatus.FAILED, JobStatus.CANCELED}:
                return False
            persisted = await asyncio.to_thread(_wa().db.get_transcript, transcript_id)
            if (
                not persisted
                or persisted.get("status") not in {"failed", "stopped"}
                or persisted.get("step") == "Deleting"
                or persisted.get("type") != job.job_type.value
            ):
                return False
            if not await asyncio.to_thread(self._job_store.checkpoint_resume_available, job.id):
                raise ValueError("This transcription has an unresolved provider request and cannot be resumed safely")
            source = await asyncio.to_thread(self._job_store.checkpoint_source_path, job.id)
            if source is None or not source.is_file():
                raise ValueError("The original transcription source is no longer available")
            digest = await to_thread_cancellation_barrier(source_sha256, source)
            rec = self._record_from_persisted_data(persisted)
            if job.job_type == JobType.FILE:
                rec.source_url = str(source)
            self._remember_job_id(transcript_id, job.id)
            # Reconstructing the immutable route also checks vocabulary,
            # endpoint and model evidence before authorizing new missing parts.
            await self._load_or_freeze_background_route(rec, workload=job.job_type.value)
            accepted, pending_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(
                    self._job_store.queue_checkpoint_resume,
                    job.id,
                    source_digest=digest,
                    expected_attempt=job.attempts,
                    expected_parent=(rec.status, rec.updated_at),
                    duplicate_guard=_wa().db.resume_duplicate_guard if check_duplicates else None,
                )
            )
            if not accepted:
                if pending_cancel is not None:
                    raise pending_cancel
                raise ValueError("The transcription source or job ownership changed")
            # The bound marker also allows startup to finish an interrupted
            # parent transition. A later stop must supersede this request.
            self._schedule_retry_scan(0.0)
            try:
                reopened, reopen_cancel = await await_with_delayed_cancellation(
                    self._reopen_checkpoint_parent(rec, job.id)
                )
            except Exception as exc:
                # The queue commit is the acceptance point. Reporting a
                # failed POST here would invite a second submission even
                # though the restart scan can already complete this request.
                _wa().logger.warning("Queued checkpoint parent pending (error_type={})", type(exc).__name__)
                reopened, reopen_cancel = True, None
            # The dispatcher reloads the durable parent if it gets a slot.
            # Until then a peer can claim, stop or delete this request, even
            # if we missed the acknowledgement of a successful projection.
            self._remove_from_history(transcript_id)
            self._job_ids_by_transcript.pop(transcript_id, None)
            pending_cancel = reopen_cancel or pending_cancel
            if pending_cancel is not None:
                raise pending_cancel
            if not reopened:
                await self._broadcast_history_updated()
                return True
        await self.resume_pending_jobs()
        self._emit_workflow_event(
            message="Checkpointed transcription resume accepted",
            event="api.job.resume_accepted",
            workflow=rec.type,
            stage="resume",
            record=rec,
            outcome="queued",
            meta={"attempt": job.attempts, "resume": True},
        )
        await self._broadcast_history_updated(record=self._get_history_record(transcript_id), reason="resumed")
        return True

    async def _mark_job_provider_request_safe_to_retry(
        self,
        rec: TranscriptRecord,
        *,
        provider: str,
    ) -> bool:
        if str(provider or "").strip().lower() == "onnx_local":
            return False
        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            return False
        updated = await asyncio.to_thread(
            self._job_store.mark_provider_request_safe_to_retry,
            job_id,
        )
        if not updated:
            raise ProviderRequestAcceptanceUnknown(provider)
        return True

    async def _mark_job_provider_result_durable(
        self,
        rec: TranscriptRecord,
        *,
        provider: str,
        attempt_id: str,
    ) -> bool:
        if str(provider or "").strip().lower() == "onnx_local":
            return False
        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            return False
        updated = await asyncio.to_thread(
            self._job_store.mark_provider_result_durable,
            job_id,
            attempt_id=attempt_id,
        )
        if not updated:
            raise TranscriptPersistenceError("Could not persist the durable provider-result boundary")
        return True

    def _provider_candidates(self) -> list[str]:
        return self._provider_router.candidates()

    def _select_available_provider(self) -> str:
        return self._provider_router.select()

    def _freeze_background_provider_route(
        self,
        *,
        workload: str,
        provider: str,
        language: str,
        language_is_frozen: bool = False,
        model: str | None = None,
        transport: str | None = None,
        provider_route: str | None = None,
        audio_input_format: str | None = None,
        audio_selection_mode: str | None = None,
        audio_preparation_implementation: str | None = None,
        provider_region: str | None = None,
        provider_endpoint_sha256: str | None = None,
    ) -> FrozenTranscriptionRoute:
        local_status = self._speaker_diarizer.status()
        provider_key = str(provider or "").strip().lower()
        resolved_region = ""
        endpoint_identity = ""
        if provider_key in {"soniox", "soniox_async"}:
            resolved_region = normalize_soniox_region(provider_region or _wa().Config.SONIOX_REGION)
            endpoint_identity = soniox_rest_api_base_url(resolved_region).rstrip("/")
        elif provider_key == "azure_mai":
            resolved_region = (
                str(provider_region or getattr(_wa().Config, "AZURE_MAI_REGION", "northeurope")).strip().lower()
            )
            endpoint_identity = f"azure-mai-region:{resolved_region}"
        elif provider_key == "speechmatics":
            endpoint_identity = speechmatics_realtime_base_url(_wa().os.getenv("SPEECHMATICS_RT_URL"))
        elif provider_key == "speechmatics_async":
            endpoint_identity = (
                _wa()
                .os.getenv(
                    "SCRIBER_SPEECHMATICS_BATCH_BASE_URL",
                    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
                )
                .rstrip("/")
            )
        elif provider_key == "groq":
            endpoint_identity = "https://api.groq.com/openai/v1"
        elif provider_key == "openrouter_stt":
            endpoint_identity = "https://openrouter.ai/api/v1/audio/transcriptions"
        elif provider_key in {"meta_stt", "meta_stt_async"}:
            endpoint_identity = "https://api.meta.ai/v1/asr/transcribe"
        resolved_endpoint_sha256 = (
            hashlib.sha256(endpoint_identity.encode("utf-8")).hexdigest() if endpoint_identity else ""
        )
        expected_endpoint_sha256 = str(provider_endpoint_sha256 or "").strip().lower()
        if expected_endpoint_sha256 and expected_endpoint_sha256 != resolved_endpoint_sha256:
            raise TranscriptPersistenceError("Persisted provider endpoint no longer matches the frozen route")
        custom_endpoint = (
            provider_key == "speechmatics"
            and speechmatics_realtime_endpoint_is_custom(_wa().os.getenv("SPEECHMATICS_RT_URL"))
        ) or (
            provider_key == "speechmatics_async"
            and speechmatics_batch_endpoint_is_custom(_wa().os.getenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL"))
        )
        return freeze_provider_route(
            workload=workload,
            provider=provider,
            language=language,
            language_is_frozen=language_is_frozen,
            model=model,
            transport=transport,
            provider_route=provider_route,
            audio_input_format=audio_input_format,
            audio_selection_mode=audio_selection_mode,
            audio_preparation_implementation=(audio_preparation_implementation),
            custom_endpoint=custom_endpoint,
            provider_region=resolved_region,
            provider_endpoint_sha256=resolved_endpoint_sha256,
            diarization_requested=True,
            local_worker_manifest={
                "enabled": bool(_wa().Config.SPEAKER_DIARIZATION_FALLBACK_ENABLED),
                "engine": "sherpa-onnx",
                "componentPresent": bool(local_status.get("installed")),
                "workerVersion": str(local_status.get("workerVersion") or "unknown"),
            },
        )

    @staticmethod
    def _job_execution_route(
        route: FrozenTranscriptionRoute,
        *,
        prepared: PreparedProviderAudio | None = None,
    ) -> dict[str, Any]:
        vocabulary_terms = [item.strip() for item in route.custom_vocab.split(",") if item.strip()]
        safe: dict[str, Any] = {
            "provider": route.provider,
            "providerRoute": route.provider_route,
            "model": route.model,
            "transport": route.transport,
            "language": route.language,
            "responseShape": route.response_shape,
            "timestampMode": route.timestamp_mode,
            "diarizationMode": route.diarization_mode,
            "parserId": route.parser_id,
            "parserVersion": route.parser_version,
            "audioInputFormat": (route.audio_input_format.value if route.audio_input_format is not None else None),
            "providerAudioCapabilityId": (route.provider_audio_capability_id or None),
            "providerAudioCapabilityRevision": (route.provider_audio_capability_revision or None),
            "audioInputFormatVerified": route.audio_input_format_verified,
            "audioSelectionMode": (
                route.audio_selection_mode.value if route.audio_selection_mode is not None else None
            ),
            "audioPreparationImplementation": (route.audio_preparation_implementation or None),
            "customVocabularyPresent": bool(vocabulary_terms),
            "customVocabularyCount": len(vocabulary_terms),
            "customVocabularySha256": (
                hashlib.sha256(route.custom_vocab.encode("utf-8")).hexdigest() if vocabulary_terms else None
            ),
            "providerRegion": route.provider_region or None,
            "providerEndpointSha256": (route.provider_endpoint_sha256 or None),
        }
        if prepared is not None:
            safe.update(prepared.frozen_request_options())
        return safe

    def _persisted_job_execution_route(
        self,
        transcript_id: str,
        *,
        include_planned_fallback: bool = False,
    ) -> dict[str, Any] | None:
        job_id = self._job_ids_by_transcript.get(transcript_id)
        if not job_id:
            return None
        job = self._job_store.get(job_id)
        if job is None:
            return None
        route = job.payload.get("executionRoute")
        if not isinstance(route, dict) and include_planned_fallback:
            route = job.payload.get("plannedFallbackRoute")
        return dict(route) if isinstance(route, dict) else None

    @staticmethod
    def _persisted_endpoint_evidence_complete(persisted: Any) -> bool:
        """Require endpoint identity for routes whose destination can drift."""

        if not isinstance(persisted, dict):
            return False
        provider = str(persisted.get("provider") or "").strip().lower()
        endpoint_bound = {
            "soniox",
            "soniox_async",
            "azure_mai",
            "groq",
            "openrouter_stt",
            "speechmatics",
            "speechmatics_async",
        }
        if provider not in endpoint_bound:
            return True
        endpoint_sha256 = str(persisted.get("providerEndpointSha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", endpoint_sha256):
            return False
        if provider in {"soniox", "soniox_async", "azure_mai"}:
            return bool(str(persisted.get("providerRegion") or "").strip())
        return True

    @staticmethod
    def _persisted_route_matches_recovery_snapshot(
        persisted: dict[str, Any],
        route: FrozenTranscriptionRoute,
        recovery: RecoveryBundle,
    ) -> bool:
        """Bind a paid durable result to the exact selected job route."""

        snapshot = recovery.route_snapshot
        core_matches = all(
            (
                snapshot.workload == route.workload,
                snapshot.source_track == route.source_track,
                snapshot.provider == route.provider,
                snapshot.model == route.model,
                snapshot.transport == str(persisted.get("transport") or ""),
                snapshot.language == (str(persisted.get("language") or "") or "auto"),
                snapshot.response_shape == route.response_shape,
                snapshot.timestamp_mode == route.timestamp_mode,
                snapshot.diarization_mode == route.diarization_mode,
                snapshot.parser_id == route.parser_id,
                snapshot.parser_version == route.parser_version,
                # The local worker manifest is not compared. The job never froze it,
                # and it follows a setting and a status that change across restarts.
            )
        )
        if not core_matches:
            return False
        options = snapshot.request_options
        expected_options = {
            "providerRoute": persisted.get("providerRoute") or None,
            "audioInputFormat": persisted.get("audioInputFormat") or None,
            "providerAudioCapabilityId": (persisted.get("providerAudioCapabilityId") or None),
            "providerAudioCapabilityRevision": (persisted.get("providerAudioCapabilityRevision") or None),
            "audioInputFormatVerified": persisted.get("audioInputFormatVerified"),
            "audioSelectionMode": persisted.get("audioSelectionMode") or None,
            "audioPreparationImplementation": (persisted.get("audioPreparationImplementation") or None),
            "customVocabularyPresent": bool(persisted.get("customVocabularyPresent", False)),
            "customVocabularyCount": int(persisted.get("customVocabularyCount", 0) or 0),
            "customVocabularySha256": (persisted.get("customVocabularySha256") or None),
            "providerRegion": persisted.get("providerRegion") or None,
            "providerEndpointSha256": (persisted.get("providerEndpointSha256") or None),
            "speakerDiarizationRequested": route.diarization_mode != "disabled",
        }
        return all(options.get(key) == value for key, value in expected_options.items())

    @staticmethod
    def _persisted_job_route_matches_bundle(
        persisted: Any,
        recovery: RecoveryBundle,
    ) -> bool:
        """Compare a job's privacy-safe route evidence with one exact stage."""

        if not isinstance(persisted, dict):
            return False
        required_vocab = {
            "customVocabularyPresent",
            "customVocabularyCount",
            "customVocabularySha256",
        }
        if not required_vocab.issubset(
            persisted
        ) or not _wa().ScriberWebController._persisted_endpoint_evidence_complete(persisted):
            return False
        snapshot = recovery.route_snapshot
        contract_fields = {
            "responseShape": "response_shape",
            "timestampMode": "timestamp_mode",
            "diarizationMode": "diarization_mode",
            "parserId": "parser_id",
            "parserVersion": "parser_version",
        }
        if any(key in persisted for key in contract_fields) and any(
            persisted.get(key) != getattr(snapshot, attribute) for key, attribute in contract_fields.items()
        ):
            return False
        if not all(
            (
                snapshot.provider == str(persisted.get("provider") or ""),
                snapshot.model == str(persisted.get("model") or ""),
                snapshot.transport == str(persisted.get("transport") or ""),
                snapshot.language == (str(persisted.get("language") or "") or "auto"),
            )
        ):
            return False
        options = snapshot.request_options
        expected = {
            "providerRoute": persisted.get("providerRoute") or None,
            "audioInputFormat": persisted.get("audioInputFormat") or None,
            "providerAudioCapabilityId": (persisted.get("providerAudioCapabilityId") or None),
            "providerAudioCapabilityRevision": (persisted.get("providerAudioCapabilityRevision") or None),
            "audioInputFormatVerified": persisted.get("audioInputFormatVerified"),
            "audioSelectionMode": persisted.get("audioSelectionMode") or None,
            "audioPreparationImplementation": (persisted.get("audioPreparationImplementation") or None),
            "customVocabularyPresent": persisted.get("customVocabularyPresent"),
            "customVocabularyCount": persisted.get("customVocabularyCount"),
            "customVocabularySha256": (persisted.get("customVocabularySha256") or None),
            "providerRegion": persisted.get("providerRegion") or None,
            "providerEndpointSha256": (persisted.get("providerEndpointSha256") or None),
        }
        return all(options.get(key) == value for key, value in expected.items())

    def _provider_result_bundle_for_attempt(
        self,
        attempt_id: str,
    ) -> RecoveryBundle:
        """Load exact paid evidence, including an already committed attempt."""

        attempt = self._transcript_artifacts.require_attempt(attempt_id)
        if attempt.state in {
            AttemptState.PROVIDER_RESULT_READY,
            AttemptState.DIARIZING,
            AttemptState.CANONICALIZING,
            AttemptState.COMMITTING,
        }:
            return self._transcript_artifacts.get_recovery_bundle(attempt_id)
        if attempt.state != AttemptState.COMPLETED:
            raise TranscriptPersistenceError("Bound provider result is no longer locally recoverable")
        snapshot = self._transcript_artifacts.get_route_snapshot(attempt_id)
        stage = self._transcript_artifacts.get_stage_result(attempt_id)
        head = self._transcript_artifacts.get_head(attempt.transcript_id)
        artifact = self._transcript_artifacts.get_artifact(head.artifact_id) if head is not None else None
        if snapshot is None or stage is None or artifact is None or artifact.attempt_id != attempt_id:
            raise TranscriptPersistenceError("Completed provider result is missing its canonical artifact")
        return RecoveryBundle(
            attempt=attempt,
            route_snapshot=snapshot,
            stage_result=stage,
        )

    async def _provider_result_bundle_for_attempt_async(
        self,
        attempt_id: str,
    ) -> RecoveryBundle:
        return await asyncio.to_thread(
            self._provider_result_bundle_for_attempt,
            attempt_id,
        )

    async def _promote_completed_artifact_duration(
        self,
        rec: TranscriptRecord,
        bundle: RecoveryBundle,
        artifact: CanonicalArtifact,
    ) -> bool:
        resolved_duration = _wa()._resolved_artifact_duration_label(
            rec.duration,
            bundle.stage_result.units,
            bundle.stage_result.evidence,
        )
        if _wa()._resolved_media_duration_seconds(None, resolved_duration) < 1.0:
            return False
        promoted = await to_thread_cancellation_barrier(
            self._transcript_artifacts.promote_completed_projection_duration,
            rec.id,
            expected_attempt_id=bundle.attempt.id,
            expected_artifact_id=artifact.id,
            duration=resolved_duration,
        )
        rec.duration = resolved_duration
        return promoted

    async def _recover_bound_provider_result(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
    ) -> str | None:
        """Finish exactly the paid attempt bound to this job, without source I/O."""

        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            return None
        job = await asyncio.to_thread(self._job_store.get, job_id)
        if not self._job_claim_matches(rec, job):
            raise JobClaimLost("The paid result belongs to a newer worker")
        if (
            job is None
            or job.provider_request_attempt != job.attempts
            or job.provider_request_state != PROVIDER_REQUEST_RESULT_DURABLE
        ):
            return None
        attempt_id = job.provider_result_attempt_id
        self._publish_media_progress(rec, "finalizing")
        if not attempt_id:
            raise TranscriptPersistenceError("Durable provider result is missing its exact attempt binding")
        persisted = job.payload.get("executionRoute")
        if not isinstance(persisted, dict):
            raise TranscriptPersistenceError("Durable provider result is missing its frozen execution route")
        bundle = await self._provider_result_bundle_for_attempt_async(attempt_id)
        if bundle.attempt.transcript_id != rec.id or not self._persisted_route_matches_recovery_snapshot(
            persisted,
            route,
            bundle,
        ):
            raise TranscriptPersistenceError("Durable provider result does not match the frozen job route")
        if bundle.attempt.state == AttemptState.COMPLETED:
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
            if artifact is None or artifact.attempt_id != attempt_id:
                raise TranscriptPersistenceError("Completed provider result is not the canonical transcript head")
            promoted = await self._promote_completed_artifact_duration(rec, bundle, artifact)
            if rec.status == "completed" and not promoted:
                raise TranscriptPersistenceError("Completed provider result duration could not be projected")
            content = self._transcript_artifacts.render_legacy_content(artifact.segments)
            rec.replace_content(content)
        else:
            attempt, owner, claimed = await self._begin_transcript_artifact_async(
                rec,
                route,
                recovery_attempt_id=attempt_id,
            )
            if claimed is None or claimed.attempt.id != attempt_id:
                raise TranscriptPersistenceError("Exact provider-result recovery claim was not honored")
            try:
                content = await self._commit_transcript_artifact_async(
                    rec,
                    attempt=attempt,
                    owner=owner,
                    transcript_text=claimed.stage_result.transcript_text,
                    units=claimed.stage_result.units,
                    evidence=claimed.stage_result.evidence,
                )
            except (Exception, asyncio.CancelledError) as exc:
                # The durable stage survives. Release only this worker's
                # lease so the next owner can finish it without a timeout.
                await self._terminate_artifact_attempt_before_result_async(
                    attempt, owner=owner, canceled=isinstance(exc, asyncio.CancelledError)
                )
                raise
        await self._record_job_executed_route(rec, route)
        return content

    async def _select_job_execution_route(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
        *,
        prepared: PreparedProviderAudio | None = None,
    ) -> None:
        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            raise TranscriptPersistenceError("Background job is missing its frozen execution route")
        selected = self._job_execution_route(route, prepared=prepared)
        existing = await asyncio.to_thread(self._persisted_job_execution_route, rec.id)
        if existing is not None and "responseShape" not in existing:
            for key in ("responseShape", "timestampMode", "diarizationMode", "parserId", "parserVersion"):
                selected.pop(key, None)
        updated = await asyncio.to_thread(
            self._job_store.freeze_execution_route,
            job_id,
            selected,
        )
        if not updated:
            raise TranscriptPersistenceError("Background job execution route changed before provider upload")

    async def _record_job_executed_route(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
        *,
        prepared: PreparedProviderAudio | None = None,
    ) -> None:
        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            raise TranscriptPersistenceError("Background job is missing its selected execution route")
        executed = self._job_execution_route(route, prepared=prepared)
        existing = await asyncio.to_thread(self._persisted_job_execution_route, rec.id)
        if existing is not None and "responseShape" not in existing:
            for key in ("responseShape", "timestampMode", "diarizationMode", "parserId", "parserVersion"):
                executed.pop(key, None)
        updated = await asyncio.to_thread(
            self._job_store.record_executed_route,
            job_id,
            executed,
        )
        if not updated:
            raise TranscriptPersistenceError("Background job executed route does not match its frozen selection")

    async def _finalize_job_execution_route(
        self,
        rec: TranscriptRecord,
        route: FrozenTranscriptionRoute,
        prepared: PreparedProviderAudio,
    ) -> None:
        await self._select_job_execution_route(rec, route, prepared=prepared)

    @staticmethod
    def _restore_response_contract(
        route: FrozenTranscriptionRoute, persisted: dict[str, Any]
    ) -> FrozenTranscriptionRoute:
        fields = {
            "responseShape": "response_shape",
            "timestampMode": "timestamp_mode",
            "diarizationMode": "diarization_mode",
            "parserId": "parser_id",
            "parserVersion": "parser_version",
        }
        if any(key in persisted for key in fields):
            if not all(isinstance(persisted.get(key), str) and persisted[key] for key in fields):
                raise TranscriptPersistenceError("Persisted provider response contract is incomplete")
            return replace(route, **{attribute: persisted[key] for key, attribute in fields.items()})
        # Jobs written before part checkpointing used parser v2 and the
        # OpenRouter text-only response, including MAI2. Preserve that request
        # and recovery identity instead of silently upgrading frozen jobs.
        legacy = {"parser_version": "2"}
        if route.provider == "openrouter_stt":
            legacy.update(response_shape="final_text", timestamp_mode="estimated")
        return replace(route, **legacy)

    async def _load_or_freeze_background_route(
        self,
        rec: TranscriptRecord,
        *,
        workload: str,
        allow_unready_provider: bool = False,
    ) -> FrozenTranscriptionRoute:
        persisted = await asyncio.to_thread(
            self._persisted_job_execution_route,
            rec.id,
            include_planned_fallback=(workload == "youtube" and allow_unready_provider),
        )
        if persisted is None:
            provider = self._select_available_provider()
            route = self._freeze_background_provider_route(
                workload=workload,
                provider=provider,
                language=rec.language,
            )
            job_id = self._job_ids_by_transcript.get(rec.id)
            if not job_id or not await asyncio.to_thread(
                self._job_store.freeze_execution_route,
                job_id,
                self._job_execution_route(route),
            ):
                raise TranscriptPersistenceError("Could not freeze the background provider route")
        else:
            provider = str(persisted.get("provider") or "").strip().lower()
            model = str(persisted.get("model") or "").strip()
            if not provider or not model:
                raise TranscriptPersistenceError("Persisted background provider route is incomplete")
            vocabulary_evidence_fields = {
                "customVocabularyPresent",
                "customVocabularyCount",
                "customVocabularySha256",
            }
            if not vocabulary_evidence_fields.issubset(persisted):
                # Jobs created before vocabulary evidence was part of the
                # frozen route cannot prove which request semantics were used.
                # Treat that as unknown instead of silently equating it with
                # an empty current vocabulary and risking a changed upload.
                raise TranscriptPersistenceError("Persisted provider vocabulary evidence is incomplete")
            if not self._persisted_endpoint_evidence_complete(persisted):
                raise TranscriptPersistenceError("Persisted provider endpoint evidence is incomplete")
            verified_format = (
                str(persisted.get("audioInputFormat") or "").strip()
                if persisted.get("audioInputFormatVerified") is True
                else None
            )
            route = self._freeze_background_provider_route(
                workload=workload,
                provider=provider,
                language=str(persisted.get("language") or rec.language),
                language_is_frozen=True,
                model=model,
                transport=str(persisted.get("transport") or "") or None,
                provider_route=str(persisted.get("providerRoute") or "") or None,
                audio_input_format=verified_format,
                audio_selection_mode=(str(persisted.get("audioSelectionMode") or "") or None),
                audio_preparation_implementation=(str(persisted.get("audioPreparationImplementation") or "") or None),
                provider_region=(str(persisted.get("providerRegion") or "") or None),
                provider_endpoint_sha256=(str(persisted.get("providerEndpointSha256") or "") or None),
            )
            route = self._restore_response_contract(route, persisted)
            expected_capability_id = str(persisted.get("providerAudioCapabilityId") or "")
            expected_revision = str(persisted.get("providerAudioCapabilityRevision") or "")
            if expected_capability_id and (
                route.provider_audio_capability_id != expected_capability_id
                or route.provider_audio_capability_revision != expected_revision
            ):
                raise TranscriptPersistenceError("Persisted provider audio capability no longer matches")
        durable_recovery = False
        job_id = self._job_ids_by_transcript.get(rec.id)
        job = await asyncio.to_thread(self._job_store.get, job_id) if job_id else None
        if (
            persisted is not None
            and job is not None
            and job.provider_request_state == PROVIDER_REQUEST_RESULT_DURABLE
            and job.provider_request_attempt == job.attempts
        ):
            attempt_id = job.provider_result_attempt_id
            if attempt_id:
                recovery = await self._provider_result_bundle_for_attempt_async(attempt_id)
                durable_recovery = (
                    self._persisted_route_matches_recovery_snapshot(
                        persisted,
                        route,
                        recovery,
                    )
                    and recovery.attempt.transcript_id == rec.id
                )
            if not durable_recovery:
                raise TranscriptPersistenceError("Durable provider result does not match the frozen job route")

        if persisted is not None and not durable_recovery:
            current_route = self._job_execution_route(route)
            for key in (
                "customVocabularyPresent",
                "customVocabularyCount",
                "customVocabularySha256",
            ):
                expected = persisted.get(key)
                if expected != current_route.get(key):
                    raise TranscriptPersistenceError("Persisted provider vocabulary no longer matches settings")

        if not allow_unready_provider and not durable_recovery:
            if route.provider == "onnx_local":
                _wa()._validate_local_provider_ready(route.provider, model=route.model)
            else:
                _wa()._validate_provider_ready(route.provider)
        return route

    def _validate_live_provider_ready(self, provider: str) -> None:
        _wa()._validate_provider_ready(provider)

    def _record_provider_success(self, provider: str) -> None:
        self._provider_router.record_success(provider)

    def _record_provider_failure(self, provider: str, error: Exception | str) -> None:
        # Native capture fails before the provider can accept audio. Counting
        # those failures would incorrectly open a healthy provider's circuit.
        if provider_user_error(provider, error).provider == "microphone":
            return
        self._provider_router.record_failure(provider, error)

    def _record_live_mic_provider_failure(
        self,
        session_id: str | None,
        provider: str,
        error: Exception | str,
    ) -> None:
        # Both on_pipeline_error and _stop_listening_session can observe the same
        # terminal provider failure for one Live Mic dictation. Count it once so
        # transient errors do not prematurely trip the circuit breaker.
        if session_id:
            recorded = getattr(self, "_live_mic_provider_failure_recorded", None)
            if not isinstance(recorded, set):
                recorded = set()
                self._live_mic_provider_failure_recorded = recorded
            if session_id in recorded:
                return
            if len(recorded) >= 128:
                recorded.clear()
            recorded.add(session_id)
        self._record_provider_failure(provider, error)

    def _retry_delay_seconds(self, attempts: int) -> float:
        exponent = max(0, int(attempts) - 1)
        delay = self._job_retry_base_seconds * (2**exponent)
        return min(self._job_retry_max_seconds, delay)

    def _schedule_retry_scan(self, delay_seconds: float) -> None:
        self._retry_scheduler.schedule_in(delay_seconds)

    async def _request_soniox_cleanup(self) -> None:
        """Supervise bounded remote cleanup while local deletion remains prompt."""
        if getattr(self, "_shutting_down", False):
            return
        current = getattr(self, "_soniox_cleanup_task", None)
        if current is not None and not current.done():
            return
        try:
            if not await asyncio.to_thread(self._job_store.list_soniox_cleanup, limit=1):
                return
        except Exception as exc:
            _wa().logger.warning("Deferred Soniox cleanup could not be read (error_type={})", type(exc).__name__)
            self._schedule_retry_scan(60.0)
            return

        async def drain() -> None:
            from src.soniox_cleanup import drain_soniox_cleanup

            try:
                await drain_soniox_cleanup(store=self._job_store, transport=self._provider_http_transport)
            except Exception as exc:
                _wa().logger.warning("Deferred Soniox cleanup failed (error_type={})", type(exc).__name__)
            finally:
                if not self._shutting_down and await asyncio.to_thread(self._job_store.list_soniox_cleanup, limit=1):
                    self._schedule_retry_scan(60.0)

        self._soniox_cleanup_task = self._spawn_detached(drain(), name="soniox_resource_cleanup")

    async def _schedule_next_retry_scan_from_store(self) -> None:
        try:
            # Include tasks just registered by this scan. Completion wakes the
            # scheduler, and uncertain commits have their own reconciliation timer.
            delay = await asyncio.to_thread(
                self._job_store.seconds_until_next_retry,
                excluded_transcript_ids=(
                    *self._running_tasks,
                    *self._uncertain_job_commits,
                    *self._pending_retry_cancels,
                    *self._background_job_cancel_requests,
                    *self._blocked_job_recovery,
                ),
            )
            if await asyncio.to_thread(self._job_store.list_soniox_cleanup, limit=1):
                delay = min(delay, 60.0) if delay is not None else 60.0
        except Exception as exc:  # pragma: no cover - best effort
            _wa().logger.warning(f"Failed to query next retry delay: {exc}")
            return
        # An empty store snapshot must not cancel a completion or
        # reconciliation wake armed during this scan.
        if delay is not None:
            self._schedule_retry_scan(delay)

    async def _schedule_retry_if_allowed(self, rec: TranscriptRecord, error: Exception | str) -> bool:
        if rec._job_claim_lost or isinstance(error, JobClaimLost):
            self._discard_job_claim(rec)
            return True
        persistence_retry = isinstance(error, TranscriptPersistenceError)
        job_id = self._job_ids_by_transcript.get(rec.id)
        if not job_id:
            return False
        try:
            job = await asyncio.to_thread(self._job_store.get, job_id)
        except Exception as exc:
            _wa().logger.warning(f"Failed to load retry state for transcript {rec.id}: {exc}")
            return False
        if not self._job_claim_matches(rec, job):
            return True
        if not job:
            return False
        attempts = max(1, int(job.attempts))
        current_fence = job.provider_request_state if job.provider_request_attempt == job.attempts else ""
        error_attempt_id = str(getattr(error, "provider_result_attempt_id", "") or "").strip()
        if current_fence == PROVIDER_REQUEST_MAY_BE_COMMITTED and error_attempt_id:
            try:
                bundle = await self._provider_result_bundle_for_attempt_async(error_attempt_id)
                if bundle.attempt.transcript_id != rec.id:
                    return False
                repaired = await asyncio.to_thread(
                    self._job_store.mark_provider_result_durable,
                    job_id,
                    attempt_id=error_attempt_id,
                )
                if not repaired:
                    return False
                job = await asyncio.to_thread(self._job_store.get, job_id)
                if job is None:
                    return False
                current_fence = job.provider_request_state if job.provider_request_attempt == job.attempts else ""
            except Exception as repair_exc:
                _wa().logger.warning(
                    "Could not bind durable provider evidence for transcript {}: {}",
                    rec.id,
                    type(repair_exc).__name__,
                )
                return False
        if current_fence == PROVIDER_REQUEST_RESULT_DURABLE:
            if not job.provider_result_attempt_id:
                return False
            delay_seconds = self._retry_delay_seconds(attempts)
            retry_at = (_wa().datetime.now() + timedelta(seconds=delay_seconds)).isoformat()
            queued = await asyncio.to_thread(
                self._job_store.queue_provider_result_recovery,
                job_id,
                retry_at=retry_at,
                expected_job=job,
            )
            if not queued:
                # Another controller can finish or reclaim the same paid
                # result while we calculate the retry. Its provider result
                # id stays the same, but its job revision is different.
                self._discard_job_claim(rec)
                return True
            retry_label = round(delay_seconds)
            rec.status = "processing"
            rec.step = f"Retrying local completion in {retry_label}s"
            rec.updated_at = _wa().datetime.now().isoformat()
            rec.reset_transcription_attempt()
            rec._queued_retry = (job_id, job.attempts)
            self._publish_media_progress(rec, "retrying", eta_seconds=retry_label or None)
            rec._persistence_failed = persistence_retry
            self._schedule_retry_scan(delay_seconds)
            self._emit_workflow_event(
                message="Durable provider result scheduled for local recovery",
                event="api.job.retry_scheduled",
                workflow=rec.type,
                stage="retry",
                record=rec,
                outcome="queued",
                meta={"attempt": attempts, "delay_seconds": delay_seconds, "provider_replay": False},
            )
            return True
        if current_fence == PROVIDER_REQUEST_MAY_BE_COMMITTED or getattr(
            error, "provider_request_may_be_committed", False
        ):
            self._emit_workflow_event(
                message="Automatic retry suppressed: provider request outcome is unknown",
                event="api.job.retry_suppressed",
                workflow=rec.type,
                stage="retry",
                record=rec,
                level="WARNING",
                outcome="blocked",
                meta={"attempt": attempts, "provider_replay": False},
            )
            return False
        # Sanitized provider errors intentionally omit reason phrases. Preserve
        # their authoritative HTTP classification without changing the retry
        # policy (notably rate limits) or bypassing the durable fence above.
        category = (
            provider_user_error(error.provider, error).category
            if isinstance(error, ProviderTransportError)
            else classify_error_message(str(error))
        )
        if not persistence_retry and not is_retryable(category):
            return False
        if attempts >= self._job_max_attempts:
            return False

        delay_seconds = self._retry_delay_seconds(attempts)
        retry_at = (_wa().datetime.now() + timedelta(seconds=delay_seconds)).isoformat()
        retry_label = round(delay_seconds)
        try:
            updated = await asyncio.to_thread(
                self._job_store.set_retry,
                job_id,
                retry_at=retry_at,
                last_error=str(error),
            )
        except Exception as exc:  # pragma: no cover - best effort persistence
            _wa().logger.warning(f"Failed to persist retry state for transcript {rec.id}: {exc}")
            return False
        if not updated:
            _wa().logger.info(
                "Skipping retry for transcript {} because its persisted job is no longer running",
                rec.id,
            )
            try:
                current = await asyncio.to_thread(self._job_store.get, job_id)
            except Exception as exc:
                _wa().logger.warning(
                    "Could not reconcile terminal job state after retry CAS loss for {}: {}",
                    rec.id,
                    exc,
                )
                return False
            if current is not None and current.status in {
                JobStatus.CANCELED,
                JobStatus.COMPLETED,
                JobStatus.FAILED,
            }:
                outcome = await self._reconcile_terminal_job_projection(
                    rec,
                    current,
                    cleanup_reason="retry_cas_lost",
                )
                if outcome == _BackgroundCleanupOutcome.FAILED:
                    rec._persistence_failed = True
                # ``True`` means the exception is fully handled: either a retry
                # was scheduled or another terminal lifecycle writer won.  All
                # callers already return without projecting a competing failure
                # when this method returns true.
                return True
            return False
        rec.status = "processing"
        rec.step = f"Retrying in {retry_label}s ({attempts}/{self._job_max_attempts})"
        rec.updated_at = _wa().datetime.now().isoformat()
        rec.reset_transcription_attempt()
        rec._queued_retry = (job_id, job.attempts)
        self._publish_media_progress(rec, "retrying", eta_seconds=retry_label or None)
        rec._persistence_failed = persistence_retry
        self._schedule_retry_scan(delay_seconds)
        self._emit_workflow_event(
            message="Background transcription retry scheduled",
            event="api.job.retry_scheduled",
            workflow=rec.type,
            stage="retry",
            record=rec,
            outcome="queued",
            error_category=category.value,
            meta={"attempt": attempts, "delay_seconds": delay_seconds, "provider_replay": True},
        )
        return True
