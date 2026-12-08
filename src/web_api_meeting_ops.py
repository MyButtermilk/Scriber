"""Meeting imports, cataloging, discard, reprocessing, retry finalization, and meeting analysis."""

from __future__ import annotations

import asyncio
import hmac
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.api.meeting_catalog_routes import MeetingCatalogOutcome, MeetingDetailQuery, MeetingListQuery
from src.api.meeting_processing_routes import (
    MeetingProcessingOutcome,
    MeetingReprocessCommand,
    MeetingReprocessMode,
    MeetingRetryCommand,
)
from src.core.rest_contracts import REST_API_VERSION
from src.core.ws_contracts import meeting_import_progress_event, meeting_progress_event, meeting_state_event
from src.data.meeting_import_store import InvalidMeetingImportTransition, MeetingImportConflict, MeetingImportStatus
from src.data.meeting_store import InvalidMeetingTransition, MeetingConflict, MeetingCreate, MeetingNotFound
from src.meeting_audio_retention import compact_ready_meeting_audio
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.ffmpeg_commands import classify_ffmpeg_stderr
from src.runtime.subprocess_utils import communicate_or_kill_on_cancel, hidden_subprocess_kwargs
from src.runtime.support_bundle import redact_text
from src.web_api_meeting_helpers import _MeetingProcessingReservation


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiMeetingOpsMixin:
    """Meeting imports, cataloging, discard, reprocessing, retry finalization, and meeting analysis."""

    def schedule_meeting_import(self, import_id: str) -> bool:
        if getattr(self, "_shutting_down", False):
            return False
        existing = self._meeting_import_tasks.get(import_id)
        if existing is not None and not existing.done():
            return False
        task = self._loop.create_task(self._run_meeting_import(import_id), name=f"meeting-import-{import_id[:8]}")
        self._meeting_import_tasks[import_id] = task

        def forget(done: asyncio.Task, key: str = import_id) -> None:
            if self._meeting_import_tasks.get(key) is done:
                self._meeting_import_tasks.pop(key, None)

        task.add_done_callback(forget)
        return True

    async def _broadcast_meeting_import(self, record: Any, progress: float, status: str) -> None:
        await self.broadcast(
            meeting_import_progress_event(
                record.id,
                record.status.value,
                progress,
                status,
                received_bytes=record.received_bytes,
                expected_bytes=record.expected_bytes,
                meeting_id=record.meeting_id or None,
            )
        )

    def _meeting_import_path(self, relative_path: str) -> Path:
        root = _wa().data_dir().resolve()
        target = (root / relative_path).resolve()
        if target == root or root not in target.parents:
            raise ValueError("Meeting import storage path is invalid.")
        return target

    def _meeting_import_staging_path(self, import_id: str, relative_path: str) -> Path:
        root = _wa().data_dir().resolve()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", str(import_id)):
            raise ValueError("Meeting import ID is invalid.")
        imports_root = (root / "meeting-imports").resolve()
        if imports_root.parent != root:
            raise ValueError("Meeting import storage root is invalid.")
        job_root = (imports_root / import_id).resolve()
        target = self._meeting_import_path(relative_path)
        if job_root.parent != imports_root or target.parent != job_root:
            raise ValueError("Meeting import artifact is outside its owned staging directory.")
        return target

    async def _materialize_meeting_import_workspace(self, record: Any) -> tuple[Path, Path]:
        """Move one claimed import into its deterministic Meeting directory.

        ``COMMITTING`` is persisted before this method is called.  Consequently
        either the staging directory or the destination directory may exist
        after a process crash, but never an arbitrary third location.
        """
        root = _wa().data_dir().resolve()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", str(record.meeting_id)):
            raise ValueError("Meeting import workspace ID is invalid.")
        imports_root = (root / "meeting-imports").resolve()
        if imports_root.parent != root:
            raise ValueError("Meeting import storage root is invalid.")
        staging_root = (imports_root / record.id).resolve()
        meetings_root = (root / "meetings").resolve()
        if meetings_root.parent != root:
            raise ValueError("Meeting storage root is invalid.")
        meeting_root = (meetings_root / record.meeting_id).resolve()
        destination_root = (meeting_root / "import").resolve()
        if staging_root.parent != imports_root:
            raise ValueError("Meeting import staging path is invalid.")
        if meeting_root.parent != meetings_root or destination_root.parent != meeting_root:
            raise ValueError("Meeting import destination path is invalid.")

        original_name = Path(record.original_relative_path).name
        normalized_name = Path(record.normalized_relative_path).name
        if not original_name or normalized_name != "system.wav" or original_name == normalized_name:
            raise ValueError("Meeting import artifact names are invalid.")
        persisted_original = self._meeting_import_path(record.original_relative_path)
        persisted_normalized = self._meeting_import_path(record.normalized_relative_path)
        allowed_parents = {staging_root, destination_root}
        if persisted_original.parent not in allowed_parents:
            raise ValueError("Meeting import original is outside its owned workspace.")
        if persisted_normalized.parent not in allowed_parents:
            raise ValueError("Meeting import normalized audio is outside its owned workspace.")

        committed_original = destination_root / original_name
        committed_normalized = destination_root / normalized_name
        staging_exists = staging_root.is_dir()
        destination_exists = destination_root.is_dir()
        if staging_exists and destination_exists:
            raise ValueError("Meeting import has ambiguous staging and committed workspaces.")
        if not destination_exists:
            if not staging_exists:
                raise ValueError("Meeting import workspace artifacts are missing.")
            destination_root.parent.mkdir(parents=True, exist_ok=True)
            await to_thread_cancellation_barrier(_wa().os.replace, staging_root, destination_root)

        async def verify(path: Path, expected_bytes: int | None, expected_sha256: str) -> None:
            if not path.is_file():
                raise ValueError("Meeting import artifact is missing after workspace commit.")
            byte_size = int((await asyncio.to_thread(path.stat)).st_size)
            if expected_bytes is None or byte_size != int(expected_bytes):
                raise ValueError("Meeting import artifact size changed before workspace commit.")
            digest = await asyncio.to_thread(_wa()._lazy_export("MeetingFinalizer")._sha256_file, path)
            if not expected_sha256 or not hmac.compare_digest(digest, expected_sha256):
                raise ValueError("Meeting import artifact checksum changed before workspace commit.")

        await verify(committed_original, record.original_bytes, record.original_sha256)
        await verify(committed_normalized, record.normalized_bytes, record.normalized_sha256)
        return committed_original, committed_normalized

    async def _cleanup_failed_import_workspace(self, record: Any, *, allow_unowned_finalizing: bool = False) -> None:
        """Best-effort cleanup while no canonical finalizer can own the files."""
        if not record.meeting_id:
            return
        finalizer_task = self._meeting_tasks.get(record.meeting_id)
        if finalizer_task is not None and not finalizer_task.done():
            return
        try:
            meeting = await asyncio.to_thread(self._meeting_store.get, record.meeting_id)
        except MeetingNotFound:
            meeting = None
        if meeting is not None:
            if meeting["state"] in {"analyzing", "ready"}:
                return
            if meeting["state"] == "finalizing":
                if not allow_unowned_finalizing:
                    return
                meeting = await to_thread_cancellation_barrier(
                    self._meeting_store.transition,
                    record.meeting_id,
                    "finalization_failed",
                    error_code="import_commit_failed",
                    error_message="Meeting import failed before finalizer ownership.",
                )
            try:
                await to_thread_cancellation_barrier(self._meeting_store.transition, record.meeting_id, "discarded")
            except InvalidMeetingTransition, MeetingConflict:
                return
        storage_root = _wa().data_dir().resolve()
        expected_parent = (storage_root / "meetings").resolve()
        meeting_root = (expected_parent / record.meeting_id).resolve()
        if expected_parent.parent != storage_root:
            _wa().logger.error("Refusing to clean a redirected Meeting storage root")
            return
        if meeting_root.parent != expected_parent:
            _wa().logger.error("Refusing to clean an invalid Meeting import workspace path")
            return
        await _wa().remove_tree_if_exists(meeting_root)
        if meeting is not None:
            await to_thread_cancellation_barrier(self._meeting_store.delete, record.meeting_id)

    async def _run_meeting_import(self, import_id: str) -> None:
        store = self._meeting_import_store
        try:
            record = await asyncio.to_thread(store.require, import_id)
            if record.status in {
                MeetingImportStatus.COMPLETED,
                MeetingImportStatus.CANCELED,
                MeetingImportStatus.FAILED,
            }:
                return
            if record.status == MeetingImportStatus.CANCEL_REQUESTED:
                await to_thread_cancellation_barrier(store.mark_canceled, import_id)
                return
            if record.status == MeetingImportStatus.RECEIVED:
                record = await to_thread_cancellation_barrier(
                    store.transition,
                    import_id,
                    MeetingImportStatus.PROBING,
                    expected_status=MeetingImportStatus.RECEIVED,
                )
            if record.status == MeetingImportStatus.PROBING:
                await self._broadcast_meeting_import(record, 0.88, "Inspecting media")
                original_path = self._meeting_import_staging_path(record.id, record.original_relative_path)
                duration_seconds = await to_thread_cancellation_barrier(
                    _wa()._probe_media_duration_seconds, original_path
                )
                if not duration_seconds or duration_seconds <= 0:
                    raise ValueError("Meeting recording contains no usable audio.")
                final_provider = str(
                    record.profile_snapshot.get("finalProvider") or _wa().Config.MEETING_FINAL_PROVIDER
                )
                provider_duration_limit = _wa().meeting_max_duration_seconds(
                    final_provider,
                    _wa().Config.MISTRAL_ASYNC_MODEL if final_provider in {"mistral", "mistral_async"} else None,
                )
                if provider_duration_limit is not None and duration_seconds > provider_duration_limit:
                    raise ValueError(
                        f"The selected final transcription model accepts recordings up to "
                        f"{provider_duration_limit // 60} minutes. Choose a compatible model "
                        "for this Meeting import."
                    )
                record = await to_thread_cancellation_barrier(
                    store.transition,
                    import_id,
                    MeetingImportStatus.PREPARING,
                    expected_status=MeetingImportStatus.PROBING,
                    probe={"durationMs": max(1, round(duration_seconds * 1000))},
                )
            if record.status == MeetingImportStatus.PREPARING:
                await self._broadcast_meeting_import(record, 0.91, "Preparing durable meeting audio")
                original_path = self._meeting_import_staging_path(record.id, record.original_relative_path)
                job_root = original_path.parent
                normalized_part = job_root / "system.wav.part"
                normalized_path = job_root / "system.wav"
                ffmpeg = _wa().require_media_tool("ffmpeg")
                process = await asyncio.create_subprocess_exec(
                    ffmpeg,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(original_path),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-c:a",
                    "pcm_s16le",
                    "-f",
                    "wav",
                    str(normalized_part),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    **hidden_subprocess_kwargs(),
                )
                _, stderr = await communicate_or_kill_on_cancel(process)
                if process.returncode != 0 or not normalized_part.is_file():
                    reason = classify_ffmpeg_stderr(stderr.decode("utf-8", errors="replace"))
                    raise ValueError(f"Meeting audio could not be prepared ({reason}).")
                await to_thread_cancellation_barrier(_wa().os.replace, normalized_part, normalized_path)
                normalized_hash = await to_thread_cancellation_barrier(
                    _wa()._lazy_export("MeetingFinalizer")._sha256_file, normalized_path
                )
                record = await to_thread_cancellation_barrier(
                    store.mark_prepared,
                    import_id,
                    relative_path=normalized_path.relative_to(_wa().data_dir().resolve()).as_posix(),
                    byte_count=normalized_path.stat().st_size,
                    sha256=normalized_hash,
                    probe=record.probe,
                )
            while record.status == MeetingImportStatus.WAITING_FOR_WORKSPACE:
                if record.cancel_requested:
                    raise asyncio.CancelledError
                active = await asyncio.to_thread(self._meeting_store.active)
                if active is None and not self._is_listening and not self._is_stopping:
                    break
                await self._broadcast_meeting_import(record, 0.94, "Waiting for the active recording to finish")
                await asyncio.sleep(1.0)
                record = await asyncio.to_thread(store.require, import_id)
            if record.status == MeetingImportStatus.WAITING_FOR_WORKSPACE:
                record = await to_thread_cancellation_barrier(
                    store.transition,
                    import_id,
                    MeetingImportStatus.COMMITTING,
                    expected_status=MeetingImportStatus.WAITING_FOR_WORKSPACE,
                    meeting_id=uuid4().hex,
                )

            if record.status == MeetingImportStatus.COMMITTING:
                metadata = dict(record.metadata)
                profile = dict(record.profile_snapshot)
                capture_metadata = {
                    "captureKind": "meeting-file-import",
                    "origin": "imported",
                    "originalFilename": record.source_filename,
                    "durationMs": int(record.probe.get("durationMs") or 1),
                    "byteSize": record.original_bytes,
                    "importId": import_id,
                }
                while True:
                    try:
                        meeting = await asyncio.to_thread(self._meeting_store.get, record.meeting_id)
                    except MeetingNotFound:
                        active = await asyncio.to_thread(self._meeting_store.active)
                        wait_for_capture = bool(
                            self._is_listening
                            or self._is_stopping
                            or (active is not None and active["id"] != record.meeting_id)
                        )
                        if not wait_for_capture:
                            try:
                                meeting = await to_thread_cancellation_barrier(
                                    self._meeting_store.create,
                                    MeetingCreate(
                                        title=str(metadata.get("title") or Path(record.source_filename).stem),
                                        language=str(profile.get("language") or "auto"),
                                        transcription_mode="final_only",
                                        live_provider="file-import",
                                        final_provider=str(
                                            profile.get("finalProvider") or _wa().Config.MEETING_FINAL_PROVIDER
                                        ),
                                        analysis_model=str(
                                            profile.get("analysisModel") or _wa().Config.MEETING_ANALYSIS_MODEL
                                        ),
                                        aec_enabled=False,
                                        voice_library_enabled=False,
                                        consent_confirmed=False,
                                        origin="imported",
                                        audio_retention_days=int(
                                            profile.get("audioRetentionDays")
                                            or _wa().Config.MEETING_AUDIO_RETENTION_DAYS
                                        ),
                                        smart_turn_enabled=False,
                                        auto_analyze=bool(
                                            profile.get("autoAnalyze", _wa().Config.MEETING_AUTO_ANALYZE)
                                        ),
                                        capture_metadata=capture_metadata,
                                    ),
                                    meeting_id=record.meeting_id,
                                )
                            except MeetingConflict:
                                # The MeetingStore singleton constraint is the
                                # durable workspace arbiter. Imports do not own
                                # native audio and therefore must not hold the
                                # process-local audio admission lock.
                                wait_for_capture = True
                        if wait_for_capture:
                            await self._broadcast_meeting_import(
                                record, 0.95, "Waiting for the active recording to finish"
                            )
                            await asyncio.sleep(1.0)
                            continue
                    existing_import_id = str(meeting.get("captureMetadata", {}).get("importId") or "")
                    if meeting.get("origin") != "imported" or meeting["state"] == "discarded":
                        raise ValueError("Meeting import workspace is not recoverable.")
                    if existing_import_id and existing_import_id != import_id:
                        raise ValueError("Meeting import workspace belongs to another job.")
                    if not existing_import_id:
                        meeting = await to_thread_cancellation_barrier(
                            self._meeting_store.transition,
                            record.meeting_id,
                            meeting["state"],
                            capture_metadata=capture_metadata,
                        )
                    break

                committed_original, committed_normalized = await self._materialize_meeting_import_workspace(record)
                runtime_root = _wa().data_dir().resolve()
                meetings_root = (runtime_root / "meetings").resolve()
                duration_ms = int(record.probe.get("durationMs") or 1)
                await to_thread_cancellation_barrier(
                    self._meeting_store.add_audio_chunk,
                    record.meeting_id,
                    source="system",
                    sequence=0,
                    relative_path=committed_normalized.relative_to(meetings_root).as_posix(),
                    started_at_ms=0,
                    ended_at_ms=duration_ms,
                    sha256=record.normalized_sha256,
                )
                capture_metadata["originalRelativePath"] = committed_original.relative_to(meetings_root).as_posix()
                meeting = await asyncio.to_thread(self._meeting_store.get, record.meeting_id)
                if meeting["state"] in {"starting", "interrupted", "finalization_failed", "capture_failed"}:
                    meeting = await to_thread_cancellation_barrier(
                        self._meeting_store.transition,
                        record.meeting_id,
                        "finalizing",
                        capture_metadata=capture_metadata,
                    )
                record = await to_thread_cancellation_barrier(
                    store.transition,
                    import_id,
                    MeetingImportStatus.FINALIZING,
                    expected_status=MeetingImportStatus.COMMITTING,
                    original_relative_path=committed_original.relative_to(runtime_root).as_posix(),
                    normalized_relative_path=committed_normalized.relative_to(runtime_root).as_posix(),
                )
                await self.broadcast(meeting_state_event(meeting))

            if record.status == MeetingImportStatus.FINALIZING:
                meeting = await asyncio.to_thread(self._meeting_store.get, record.meeting_id)
                chunks = await asyncio.to_thread(self._meeting_store.audio_chunks, record.meeting_id, "system")
                if not chunks:
                    raise ValueError("Committed Meeting import has no durable system audio track.")
                if meeting["state"] == "ready":
                    record = await to_thread_cancellation_barrier(
                        store.transition,
                        import_id,
                        MeetingImportStatus.COMPLETED,
                        expected_status=MeetingImportStatus.FINALIZING,
                    )
                    await self._broadcast_meeting_import(record, 1.0, "Meeting import complete")
                    return
                if meeting["state"] in {"interrupted", "finalization_failed", "capture_failed", "starting"}:
                    meeting = await to_thread_cancellation_barrier(
                        self._meeting_store.transition, record.meeting_id, "finalizing"
                    )
                if meeting["state"] == "analysis_failed":
                    error_code, error_message = _wa()._persisted_meeting_analysis_failure_details(meeting)
                    record = await to_thread_cancellation_barrier(
                        store.mark_failed,
                        import_id,
                        error_code=error_code,
                        error_message=error_message,
                    )
                    await self._broadcast_meeting_import(record, 1.0, "Meeting analysis is waiting for retry")
                    return
                if meeting["state"] == "discarded":
                    record = await to_thread_cancellation_barrier(
                        store.mark_failed,
                        import_id,
                        error_code="meeting_workspace_discarded",
                        error_message="The linked Meeting workspace was discarded.",
                    )
                    await self._broadcast_meeting_import(record, 1.0, "Meeting workspace was discarded")
                    return
                if meeting["state"] == "analyzing":
                    self.schedule_meeting_analysis(record.meeting_id)
                else:
                    self.schedule_meeting_finalization(record.meeting_id)
                await self.broadcast(meeting_state_event(meeting))
                await self._broadcast_meeting_import(record, 0.97, "Final transcription started")
        except asyncio.CancelledError:
            if getattr(self, "_shutting_down", False):
                raise
            record = await asyncio.to_thread(store.require, import_id)
            if record.status == MeetingImportStatus.CANCEL_REQUESTED:
                record = await to_thread_cancellation_barrier(store.mark_canceled, import_id)
                await _wa().remove_tree_if_exists(_wa().data_dir() / "meeting-imports" / record.id)
                await self._broadcast_meeting_import(record, 0.0, "Meeting import canceled")
            raise
        except Exception as exc:
            _wa().logger.exception("Durable Meeting import failed")
            previous = await asyncio.to_thread(store.require, import_id)
            meeting = None
            if previous.status == MeetingImportStatus.FINALIZING and previous.meeting_id:
                finalizer_task = self._meeting_tasks.get(previous.meeting_id)
                if finalizer_task is not None and not finalizer_task.done():
                    # The canonical owner has already taken over.  A secondary
                    # progress/recovery failure must not race it to FAILED.
                    return
                try:
                    meeting = await asyncio.to_thread(self._meeting_store.get, previous.meeting_id)
                except MeetingNotFound:
                    meeting = None
                if meeting is not None and meeting["state"] == "ready":
                    try:
                        completed = await to_thread_cancellation_barrier(
                            store.transition,
                            import_id,
                            MeetingImportStatus.COMPLETED,
                            expected_status=MeetingImportStatus.FINALIZING,
                        )
                        await self._broadcast_meeting_import(completed, 1.0, "Meeting import complete")
                    except Exception:
                        _wa().logger.exception("Ready Meeting import completion marker could not be repaired")
                    return
                if meeting is not None and meeting["state"] in {"finalizing", "analyzing"}:
                    failed_state = "analysis_failed" if meeting["state"] == "analyzing" else "finalization_failed"
                    if failed_state == "analysis_failed":
                        error_code, error_message = _wa()._meeting_analysis_failure_details(exc)
                    else:
                        error_code = type(exc).__name__
                        error_message = redact_text(str(exc))[:240]
                    try:
                        await to_thread_cancellation_barrier(
                            self._meeting_store.transition,
                            previous.meeting_id,
                            failed_state,
                            error_code=error_code,
                            error_message=error_message,
                        )
                    except Exception:
                        _wa().logger.exception("Meeting state could not be synchronized with import failure")
            if meeting is not None and meeting["state"] == "analyzing":
                import_error_code, import_error_message = _wa()._meeting_analysis_failure_details(exc)
            else:
                import_error_code = type(exc).__name__
                import_error_message = redact_text(str(exc))[:240]
            record = await to_thread_cancellation_barrier(
                store.mark_failed,
                import_id,
                error_code=import_error_code,
                error_message=import_error_message,
            )
            if (
                record.status == MeetingImportStatus.FAILED
                and record.meeting_id
                and previous.status == MeetingImportStatus.COMMITTING
            ):
                await self._cleanup_failed_import_workspace(
                    record,
                    allow_unowned_finalizing=True,
                )
            if record.status == MeetingImportStatus.FAILED:
                await _wa().remove_tree_if_exists(_wa().data_dir() / "meeting-imports" / record.id)
            await self._broadcast_meeting_import(record, 1.0, "Meeting import failed")

    def schedule_meeting_finalization(self, meeting_id: str, *, start_gate: asyncio.Event | None = None) -> bool:
        existing = self._meeting_tasks.get(meeting_id)
        if existing is not None and not existing.done():
            return False

        async def run() -> None:
            if start_gate is not None:
                await start_gate.wait()
            await self._run_meeting_finalization(meeting_id)

        task = self._loop.create_task(
            run(),
            name=f"meeting-finalize-{meeting_id[:8]}",
        )
        self._meeting_tasks[meeting_id] = task

        def forget(done: asyncio.Task, key: str = meeting_id) -> None:
            if self._meeting_tasks.get(key) is done:
                self._meeting_tasks.pop(key, None)

        task.add_done_callback(forget)
        return True

    def schedule_meeting_analysis(self, meeting_id: str, *, start_gate: asyncio.Event | None = None) -> bool:
        existing = self._meeting_tasks.get(meeting_id)
        if existing is not None and not existing.done():
            return False

        async def run() -> None:
            if start_gate is not None:
                await start_gate.wait()
            await self._run_meeting_analysis(meeting_id)

        task = self._loop.create_task(run(), name=f"meeting-analyze-{meeting_id[:8]}")
        self._meeting_tasks[meeting_id] = task

        def forget(done: asyncio.Task, key: str = meeting_id) -> None:
            if self._meeting_tasks.get(key) is done:
                self._meeting_tasks.pop(key, None)

        task.add_done_callback(forget)
        return True

    def schedule_meeting_speaker_reprocessing(
        self, meeting_id: str, *, start_gate: asyncio.Event | None = None
    ) -> bool:
        """Reserve the per-Meeting worker lane for a local Voice rematch."""

        existing = self._meeting_tasks.get(meeting_id)
        if existing is not None and not existing.done():
            return False

        async def run() -> dict[str, Any]:
            if start_gate is not None:
                await start_gate.wait()
            try:
                return await self._run_meeting_speaker_reprocessing(meeting_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _wa().logger.exception("Meeting speaker reprocessing failed")
                return {
                    "meetingId": meeting_id,
                    "errorCode": type(exc).__name__,
                }

        task = self._loop.create_task(run(), name=f"meeting-speaker-refresh-{meeting_id[:8]}")
        self._meeting_tasks[meeting_id] = task

        def forget(done: asyncio.Task, key: str = meeting_id) -> None:
            if self._meeting_tasks.get(key) is done:
                self._meeting_tasks.pop(key, None)

        task.add_done_callback(forget)
        return True

    async def _run_meeting_speaker_reprocessing(self, meeting_id: str) -> dict[str, Any]:
        from src.summarization import generate_text_with_model

        await self.broadcast(
            meeting_progress_event(
                meeting_id,
                "analysis",
                0.05,
                "Reading retained speaker samples locally",
            )
        )
        finalizer = _wa()._lazy_export("MeetingFinalizer")(
            self._meeting_store,
            _wa().data_dir() / "meetings",
            _wa()._create_scriber_pipeline,
            generate_text_with_model,
            self._speaker_model,
            self._speaker_diarizer,
            getattr(self, "_transcript_artifacts", None),
            provider_http_transport=getattr(self, "_provider_http_transport", None),
        )
        try:
            result = await finalizer.reprocess_speaker_identity(meeting_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            current_task = asyncio.current_task()
            task_registry = getattr(self, "_meeting_tasks", None)
            if isinstance(task_registry, dict) and task_registry.get(meeting_id) is current_task:
                task_registry.pop(meeting_id, None)
            try:
                await self.broadcast(
                    meeting_progress_event(
                        meeting_id,
                        "analysis",
                        1.0,
                        "Speaker matches could not be refreshed",
                    )
                )
            except Exception:
                _wa().logger.warning("Meeting speaker refresh failure progress could not be broadcast")
            try:
                current = await asyncio.to_thread(
                    self._meeting_store.get,
                    meeting_id,
                )
                await self.broadcast(meeting_state_event(current))
            except Exception:
                _wa().logger.warning("Meeting speaker refresh terminal state could not be broadcast")
            raise
        current_task = asyncio.current_task()
        task_registry = getattr(self, "_meeting_tasks", None)
        if isinstance(task_registry, dict) and task_registry.get(meeting_id) is current_task:
            # Release the in-memory lane before the terminal event. The WebView
            # immediately refetches capabilities on that event and must not
            # cache a stale "still processing" result after work has finished.
            task_registry.pop(meeting_id, None)
        current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
        await self.broadcast(
            meeting_progress_event(
                meeting_id,
                "analysis",
                1.0,
                "Speaker matches refreshed",
            )
        )
        await self.broadcast(meeting_state_event(current))
        return result

    def _reserve_meeting_processing(
        self,
        meeting_id: str,
        schedule: Callable[..., bool],
    ) -> _MeetingProcessingReservation | None:
        start_gate = asyncio.Event()
        if not schedule(meeting_id, start_gate=start_gate):
            return None
        return _MeetingProcessingReservation(
            start_gate=start_gate,
            task=self._meeting_tasks.get(meeting_id),
        )

    async def list_meetings(
        self,
        query: MeetingListQuery,
    ) -> MeetingCatalogOutcome:
        """Read one durable catalogue page and the independent active Meeting."""

        payload = await asyncio.to_thread(
            self._meeting_store.list,
            limit=query.limit,
            offset=query.offset,
        )
        payload["apiVersion"] = REST_API_VERSION
        payload["activeMeeting"] = await asyncio.to_thread(self._meeting_store.active)
        return MeetingCatalogOutcome(status=200, payload=payload)

    async def meeting_detail(
        self,
        meeting_id: str,
        query: MeetingDetailQuery,
    ) -> MeetingCatalogOutcome:
        """Build the public Meeting detail projection from one durable revision."""

        try:
            detail = await asyncio.to_thread(
                self._meeting_store.detail,
                meeting_id,
                revision=query.revision,
            )
            artifact_store = getattr(self, "_transcript_artifacts", None)
            final_route: dict[str, Any] | None = None
            track_results: Sequence[Any] = ()
            track_derivations: Sequence[Any] = ()
            if artifact_store is not None:

                def final_route_snapshot() -> tuple[dict[str, Any] | None, str]:
                    head = artifact_store.get_head(meeting_id)
                    if head is None:
                        return None, ""
                    artifact = artifact_store.get_artifact(head.artifact_id)
                    if artifact is None:
                        return None, ""
                    snapshot = artifact_store.get_route_snapshot(artifact.attempt_id)
                    if snapshot is None:
                        return None, ""
                    route = {
                        "provider": snapshot.provider,
                        "model": snapshot.model,
                        "transport": snapshot.transport,
                        "language": snapshot.language,
                        "timestampMode": snapshot.timestamp_mode,
                        "diarizationMode": snapshot.diarization_mode,
                    }
                    return route, str(artifact.attempt_id)

                try:
                    final_route, attempt_id = await asyncio.to_thread(final_route_snapshot)
                    detail["finalRoute"] = final_route
                    if attempt_id:
                        try:
                            list_results = getattr(artifact_store, "list_track_stage_results", None)
                            list_derivations = getattr(artifact_store, "list_track_derivations", None)
                            if callable(list_results):
                                track_results = await asyncio.to_thread(list_results, attempt_id)
                            if callable(list_derivations):
                                track_derivations = await asyncio.to_thread(list_derivations, attempt_id)
                        except Exception as exc:
                            _wa().logger.warning(
                                "Meeting processing evidence unavailable for {}: {}",
                                meeting_id,
                                type(exc).__name__,
                            )
                            track_results = ()
                            track_derivations = ()
                except Exception as exc:
                    # Historical transcript metadata is informative, not a
                    # prerequisite for opening the meeting. A damaged or
                    # partially migrated artifact must not make the entire
                    # Meeting detail endpoint unavailable.
                    _wa().logger.warning(
                        "Meeting final-route metadata unavailable for {}: {}",
                        meeting_id,
                        type(exc).__name__,
                    )
                    detail["finalRoute"] = None
            detail["processingComponents"] = _wa()._meeting_processing_components(
                detail,
                final_route=final_route,
                track_results=track_results,
                track_derivations=track_derivations,
            )
            if any(item.evidence.get("diarizationFallback") == "diarization_unavailable" for item in track_results):
                detail["diarizationFallback"] = "diarization_unavailable"
            detail["reprocessing"] = await _wa()._meeting_reprocessing_capabilities(
                self,
                detail,
            )
            detail["apiVersion"] = REST_API_VERSION
            return MeetingCatalogOutcome(status=200, payload=detail)
        except MeetingNotFound:
            return MeetingCatalogOutcome(status=404, payload={"message": "Meeting not found"})

    async def discard_meeting(
        self,
        meeting_id: str,
    ) -> MeetingCatalogOutcome:
        """Tombstone and completely remove one idle Meeting workspace."""

        async def settle_discard() -> MeetingCatalogOutcome:
            try:
                current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                processing_task = getattr(self, "_meeting_tasks", {}).get(meeting_id)
                import_store = getattr(self, "_meeting_import_store", None)
                import_job = (
                    await asyncio.to_thread(import_store.find_by_meeting_id, meeting_id)
                    if import_store is not None
                    else None
                )
                if (
                    current["state"] in {"starting", "recording", "paused", "stopping", "finalizing", "analyzing"}
                    or (processing_task is not None and not processing_task.done())
                    or (
                        import_job is not None
                        and import_job.status
                        in {
                            MeetingImportStatus.COMMITTING,
                            MeetingImportStatus.FINALIZING,
                        }
                    )
                ):
                    return MeetingCatalogOutcome(
                        status=409,
                        payload={
                            "message": (
                                "Meeting processing is still running. Wait for it to finish or fail "
                                "before discarding the workspace."
                            )
                        },
                    )
                try:
                    meeting_root = self._meeting_discard_workspace_path(meeting_id)
                except ValueError as exc:
                    return MeetingCatalogOutcome(
                        status=400,
                        payload={"message": str(exc)},
                    )
                discarded = await to_thread_cancellation_barrier(
                    self._meeting_store.transition,
                    meeting_id,
                    "discarded",
                )
                await self._settle_discarded_meeting_workspace(
                    meeting_id,
                    meeting_root=meeting_root,
                )
                await self.broadcast(meeting_state_event(discarded))
                return MeetingCatalogOutcome(
                    status=200,
                    payload={"success": True, "id": meeting_id, "apiVersion": REST_API_VERSION},
                )
            except MeetingNotFound:
                return MeetingCatalogOutcome(status=404, payload={"message": "Meeting not found"})
            except (InvalidMeetingTransition, MeetingConflict) as exc:
                return MeetingCatalogOutcome(status=409, payload={"message": str(exc)})

        outcome, pending_cancel = await await_with_delayed_cancellation(settle_discard())
        if pending_cancel is not None:
            raise pending_cancel
        return outcome

    async def reprocess_meeting(
        self,
        meeting_id: str,
        command: MeetingReprocessCommand,
    ) -> MeetingProcessingOutcome:
        """Reserve and start one durable Meeting reprocessing mode."""

        mode = command.mode
        try:
            detail = await asyncio.to_thread(self._meeting_store.detail, meeting_id)
        except MeetingNotFound:
            return MeetingProcessingOutcome(status=404, payload={"message": "Meeting not found"})
        capabilities = await _wa()._meeting_reprocessing_capabilities(self, detail)

        if mode is MeetingReprocessMode.SPEAKER_IDENTITY:
            if not capabilities["speakerIdentityAvailable"]:
                return MeetingProcessingOutcome(
                    status=409,
                    payload={
                        "message": capabilities["speakerIdentityUnavailableReason"]
                        or "Speaker matching is unavailable for this Meeting."
                    },
                )
            reservation = self._reserve_meeting_processing(
                meeting_id,
                self.schedule_meeting_speaker_reprocessing,
            )
            if reservation is None:
                return MeetingProcessingOutcome(
                    status=409,
                    payload={"message": "Meeting processing is already running."},
                )
            if reservation.task is None:
                return MeetingProcessingOutcome(
                    status=503,
                    payload={"message": "Speaker matching could not be started."},
                )
            reservation.open()
            meeting = await asyncio.to_thread(self._meeting_store.get, meeting_id)
            return MeetingProcessingOutcome(
                status=202,
                payload={
                    "apiVersion": REST_API_VERSION,
                    "meeting": meeting,
                    "mode": mode,
                },
            )

        if not capabilities["fullTranscriptAvailable"]:
            return MeetingProcessingOutcome(
                status=409,
                payload={
                    "message": capabilities["fullTranscriptUnavailableReason"]
                    or "Full Meeting retranscription is unavailable."
                },
            )

        reservation = self._reserve_meeting_processing(
            meeting_id,
            self.schedule_meeting_finalization,
        )
        if reservation is None:
            return MeetingProcessingOutcome(
                status=409,
                payload={"message": "Meeting processing is already running."},
            )
        if reservation.task is None:
            return MeetingProcessingOutcome(
                status=503,
                payload={"message": "Meeting retranscription could not be started."},
            )
        try:
            finalizing, pending_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(
                    self._meeting_store.reserve_full_reprocess,
                    meeting_id,
                    final_provider=capabilities["selectedFinalProvider"],
                    final_model=capabilities["selectedFinalModel"],
                    analysis_model=(_wa().Config.MEETING_ANALYSIS_MODEL or _wa().Config.DEFAULT_SUMMARIZATION_MODEL),
                    voice_library_enabled=bool(capabilities["voiceLibraryEnabledForRun"]),
                )
            )
            reservation.open()
            if pending_cancel is not None:
                raise pending_cancel
            await self.broadcast(meeting_state_event(finalizing))
            return MeetingProcessingOutcome(
                status=202,
                payload={
                    "apiVersion": REST_API_VERSION,
                    "meeting": finalizing,
                    "mode": mode,
                },
            )
        except asyncio.CancelledError:
            raise
        except MeetingNotFound:
            return MeetingProcessingOutcome(status=404, payload={"message": "Meeting not found"})
        except (InvalidMeetingTransition, MeetingConflict) as exc:
            return MeetingProcessingOutcome(status=409, payload={"message": str(exc)})
        except ValueError as exc:
            return MeetingProcessingOutcome(status=400, payload={"message": str(exc)})
        finally:
            await reservation.cancel_before_start()

    async def retry_meeting_finalization(
        self,
        meeting_id: str,
        command: MeetingRetryCommand,
    ) -> MeetingProcessingOutcome:
        """Reserve a durable finalization or analysis retry."""

        requested_final_provider = command.final_provider
        requested_analysis_model = command.analysis_model
        reservation: _MeetingProcessingReservation | None = None
        reopened_import: Any | None = None
        original_state = ""
        retry_state = ""
        previous_final_provider = ""
        previous_reprocess_final_model: str | None = None
        previous_analysis_model = ""
        changed_final_provider = ""
        try:
            current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
            if current["state"] not in {
                "finalization_failed",
                "analysis_failed",
                "interrupted",
                "capture_failed",
            }:
                return MeetingProcessingOutcome(
                    status=409,
                    payload={"message": "Meeting is not waiting for a finalization retry."},
                )
            original_state = str(current["state"])
            retry_state = "analyzing" if current["state"] == "analysis_failed" else "finalizing"
            previous_analysis_model = str(current.get("analysisModel") or "").strip()
            analysis_model_for_retry: str | None = None
            if retry_state == "analyzing":
                analysis_model_for_retry = _wa()._validate_summarization_model(
                    requested_analysis_model
                    or _wa().Config.MEETING_ANALYSIS_MODEL
                    or _wa().Config.DEFAULT_SUMMARIZATION_MODEL
                )
                if not _wa()._meeting_llm_model_ready(analysis_model_for_retry):
                    return MeetingProcessingOutcome(
                        status=409,
                        payload={"message": "Configure the API key for the selected Meeting analysis model first."},
                    )
            elif requested_analysis_model:
                return MeetingProcessingOutcome(
                    status=409,
                    payload={"message": "The Meeting analysis model can change only during an analysis retry."},
                )
            if requested_final_provider:
                if retry_state != "finalizing":
                    return MeetingProcessingOutcome(
                        status=409,
                        payload={
                            "message": "The final transcription provider cannot change during an analysis-only retry."
                        },
                    )
                if requested_final_provider not in _wa()._MEETING_FINAL_STT_PROVIDERS:
                    return MeetingProcessingOutcome(
                        status=400,
                        payload={"message": "Unsupported final meeting transcription provider."},
                    )
                readiness_error = _wa()._provider_readiness_error(requested_final_provider)
                if readiness_error:
                    return MeetingProcessingOutcome(
                        status=409,
                        payload={"message": readiness_error},
                    )
                current_provider = str(current.get("finalProvider") or "").strip().lower()
                capture_metadata = current.get("captureMetadata")
                is_full_reprocess = bool(
                    isinstance(capture_metadata, dict) and capture_metadata.get("reprocessKind") == "full_transcript"
                )
                if is_full_reprocess:
                    previous_reprocess_final_model = str(capture_metadata.get("reprocessFinalModel") or "").strip()
                retry_final_model = (
                    previous_reprocess_final_model
                    if requested_final_provider == current_provider and previous_reprocess_final_model is not None
                    else _wa().provider_batch_model(requested_final_provider)
                )
                provider_duration_limit = _wa().meeting_max_duration_seconds(
                    requested_final_provider,
                    retry_final_model,
                )
                if provider_duration_limit is not None:
                    durable_timeline_ms = 0
                    if is_full_reprocess:
                        retained_assets = await asyncio.to_thread(self._meeting_store.audio_assets, meeting_id)
                        _, durable_timeline_ms = await asyncio.to_thread(
                            _wa()._meeting_retranscription_audio,
                            self._meeting_store,
                            meeting_id,
                            {a["kind"]: a for a in retained_assets},
                        )
                    if not durable_timeline_ms:
                        durable_timeline_ms = max(
                            await asyncio.to_thread(
                                self._meeting_store.next_audio_offset_ms,
                                meeting_id,
                                "microphone",
                            ),
                            await asyncio.to_thread(
                                self._meeting_store.next_audio_offset_ms,
                                meeting_id,
                                "mic_clean",
                            ),
                            await asyncio.to_thread(
                                self._meeting_store.next_audio_offset_ms,
                                meeting_id,
                                "system",
                            ),
                        )
                    if durable_timeline_ms > provider_duration_limit * 1_000:
                        return MeetingProcessingOutcome(
                            status=409,
                            payload={
                                "message": (
                                    f"{_wa()._service_label(requested_final_provider)} accepts Meeting "
                                    f"tracks up to {provider_duration_limit // 60} minutes."
                                )
                            },
                        )
                if requested_final_provider != current_provider:
                    previous_final_provider = await asyncio.to_thread(
                        self._meeting_store.change_final_provider_for_retry,
                        meeting_id,
                        requested_final_provider,
                        expected_state=original_state,
                        expected_final_provider=current_provider,
                        allowed_providers=_wa()._MEETING_FINAL_STT_PROVIDERS,
                        final_model=retry_final_model,
                    )
                    changed_final_provider = requested_final_provider
            import_job = await asyncio.to_thread(
                self._meeting_import_store.find_by_meeting_id,
                meeting_id,
            )
            reservation = self._reserve_meeting_processing(
                meeting_id,
                (self.schedule_meeting_analysis if retry_state == "analyzing" else self.schedule_meeting_finalization),
            )
            if reservation is None:
                if changed_final_provider:
                    await asyncio.to_thread(
                        self._meeting_store.change_final_provider_for_retry,
                        meeting_id,
                        previous_final_provider,
                        expected_state=original_state,
                        expected_final_provider=changed_final_provider,
                        allowed_providers=_wa()._MEETING_FINAL_STT_PROVIDERS,
                        final_model=previous_reprocess_final_model,
                    )
                    changed_final_provider = ""
                return MeetingProcessingOutcome(
                    status=409,
                    payload={"message": "Meeting processing is already running."},
                )
            if import_job is not None and import_job.status == MeetingImportStatus.FAILED:
                reopened_import = await to_thread_cancellation_barrier(
                    self._meeting_import_store.transition,
                    import_job.id,
                    MeetingImportStatus.FINALIZING,
                    expected_status=MeetingImportStatus.FAILED,
                )
                await self._broadcast_meeting_import(
                    reopened_import,
                    0.97,
                    "Retrying Meeting import finalization",
                )
            finalizing = await to_thread_cancellation_barrier(
                self._meeting_store.transition,
                meeting_id,
                retry_state,
                analysis_model=analysis_model_for_retry,
            )
            reservation.open()
            await self.broadcast(meeting_state_event(finalizing))
            return MeetingProcessingOutcome(
                status=202,
                payload={**finalizing, "apiVersion": REST_API_VERSION},
            )
        except MeetingNotFound:
            return MeetingProcessingOutcome(status=404, payload={"message": "Meeting not found"})
        except ValueError as exc:
            return MeetingProcessingOutcome(status=400, payload={"message": str(exc)})
        except (
            InvalidMeetingTransition,
            MeetingConflict,
            InvalidMeetingImportTransition,
            MeetingImportConflict,
        ) as exc:
            return MeetingProcessingOutcome(status=409, payload={"message": str(exc)})
        finally:
            if reservation is not None and not reservation.opened:
                await reservation.cancel_before_start()
                if retry_state and original_state:
                    try:
                        persisted = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                        if persisted["state"] == retry_state:
                            rollback_state = (
                                "finalization_failed" if original_state == "capture_failed" else original_state
                            )
                            await to_thread_cancellation_barrier(
                                self._meeting_store.transition,
                                meeting_id,
                                rollback_state,
                                error_code=str(current.get("errorCode") or "retry_not_started"),
                                error_message=str(current.get("errorMessage") or "Meeting retry could not be started."),
                                analysis_model=(previous_analysis_model if retry_state == "analyzing" else None),
                            )
                    except Exception:
                        _wa().logger.exception("Meeting retry state reservation could not be rolled back")
                if reopened_import is not None:
                    try:
                        await to_thread_cancellation_barrier(
                            self._meeting_import_store.mark_failed,
                            reopened_import.id,
                            error_code="retry_not_started",
                            error_message="Meeting retry could not be started.",
                        )
                    except Exception:
                        _wa().logger.exception("Meeting import retry reservation could not be rolled back")
            if reservation is not None and not reservation.opened and changed_final_provider:
                try:
                    persisted = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                    if (
                        persisted.get("state") in {"finalization_failed", "capture_failed", "interrupted"}
                        and str(persisted.get("finalProvider") or "").strip().lower() == changed_final_provider
                    ):
                        await to_thread_cancellation_barrier(
                            self._meeting_store.change_final_provider_for_retry,
                            meeting_id,
                            previous_final_provider,
                            expected_state=str(persisted["state"]),
                            expected_final_provider=changed_final_provider,
                            allowed_providers=_wa()._MEETING_FINAL_STT_PROVIDERS,
                            final_model=previous_reprocess_final_model,
                        )
                except Exception:
                    _wa().logger.exception("Meeting retry provider reservation could not be rolled back")

    async def analyze_meeting_again(self, meeting_id: str) -> MeetingProcessingOutcome:
        """Reserve one durable Meeting analysis rerun."""

        reservation: _MeetingProcessingReservation | None = None
        original_state = ""
        current: dict[str, Any] = {}
        try:
            current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
            if current["state"] not in {"ready", "analysis_failed"}:
                return MeetingProcessingOutcome(
                    status=409,
                    payload={"message": "Meeting is not ready for analysis."},
                )
            original_state = str(current["state"])
            reservation = self._reserve_meeting_processing(
                meeting_id,
                self.schedule_meeting_analysis,
            )
            if reservation is None:
                return MeetingProcessingOutcome(
                    status=409,
                    payload={"message": "Meeting analysis is already running."},
                )
            analyzing = await to_thread_cancellation_barrier(
                self._meeting_store.transition,
                meeting_id,
                "analyzing",
            )
            reservation.open()
            await self.broadcast(meeting_state_event(analyzing))
            return MeetingProcessingOutcome(
                status=202,
                payload={**analyzing, "apiVersion": REST_API_VERSION},
            )
        except MeetingNotFound:
            return MeetingProcessingOutcome(status=404, payload={"message": "Meeting not found"})
        except (InvalidMeetingTransition, MeetingConflict) as exc:
            return MeetingProcessingOutcome(status=409, payload={"message": str(exc)})
        finally:
            if reservation is not None and not reservation.opened:
                await reservation.cancel_before_start()
                if original_state:
                    try:
                        persisted = await asyncio.to_thread(self._meeting_store.get, meeting_id)
                        if persisted["state"] == "analyzing":
                            await to_thread_cancellation_barrier(
                                self._meeting_store.transition,
                                meeting_id,
                                original_state,
                                error_code=str(current.get("errorCode") or ""),
                                error_message=str(current.get("errorMessage") or ""),
                            )
                    except Exception:
                        _wa().logger.exception("Meeting analysis reservation could not be rolled back")

    async def _run_meeting_analysis(self, meeting_id: str) -> None:
        from src.meeting_analysis import MEETING_ANALYSIS_SCHEMA_VERSION, analyze_meeting
        from src.summarization import generate_meeting_analysis_text

        try:
            detail = await asyncio.to_thread(self._meeting_store.detail, meeting_id)
            canonical = [item for item in detail["segments"] if item.get("revision") == "canonical"]
            if not canonical:
                raise ValueError("Canonical meeting transcript is not available.")
            await self.broadcast(
                meeting_progress_event(meeting_id, "analysis", 0.1, "Regenerating cited meeting analysis")
            )

            async def cache_get(stage: str, digest: str) -> dict[str, Any] | None:
                return await asyncio.to_thread(
                    self._meeting_store.get_analysis_chunk,
                    meeting_id,
                    stage=stage,
                    input_sha256=digest,
                    model=detail["analysisModel"],
                    schema_version=MEETING_ANALYSIS_SCHEMA_VERSION,
                )

            async def cache_put(stage: str, digest: str, payload: dict[str, Any]) -> None:
                await asyncio.to_thread(
                    self._meeting_store.put_analysis_chunk,
                    meeting_id,
                    stage=stage,
                    input_sha256=digest,
                    model=detail["analysisModel"],
                    schema_version=MEETING_ANALYSIS_SCHEMA_VERSION,
                    payload=payload,
                )

            async def analysis_progress(status: str, fraction: float) -> None:
                published_progress = 0.1 + 0.85 * fraction
                published_status = str(status)
                try:
                    snapshot = await asyncio.to_thread(
                        self._meeting_store.set_processing_progress,
                        meeting_id,
                        phase="analysis",
                        progress=published_progress,
                        status=published_status,
                    )
                except Exception as exc:
                    _wa().logger.warning(
                        "Meeting analysis progress checkpoint could not be persisted for {}: {}",
                        meeting_id,
                        type(exc).__name__,
                    )
                else:
                    if snapshot is None:
                        return
                    published_progress = float(snapshot["progress"])
                    published_status = str(snapshot["status"])
                await self.broadcast(
                    meeting_progress_event(
                        meeting_id,
                        "analysis",
                        published_progress,
                        published_status,
                    )
                )

            fallback_notice_sent = False
            fallback_notice_lock = asyncio.Lock()

            async def fallback_notice(model: str, reason: str) -> None:
                nonlocal fallback_notice_sent
                async with fallback_notice_lock:
                    if fallback_notice_sent:
                        return
                    fallback_notice_sent = True
                await analysis_progress(_wa()._meeting_analysis_fallback_status(model, reason), 0.12)

            async def generate_analysis_text(
                prompt: str,
                model: str | None = None,
                *,
                max_output_tokens: int = 2048,
            ) -> str:
                return await generate_meeting_analysis_text(
                    prompt,
                    model,
                    max_output_tokens=max_output_tokens,
                    on_fallback=fallback_notice,
                )

            payload = await analyze_meeting(
                detail["title"],
                canonical,
                detail["notes"],
                model=detail["analysisModel"],
                generate=generate_analysis_text,
                cache_get=cache_get,
                cache_put=cache_put,
                on_progress=analysis_progress,
                fallback_language=str(detail.get("language") or ""),
            )
            await asyncio.to_thread(
                self._meeting_store.save_output,
                meeting_id,
                kind="analysis",
                schema_version="1",
                payload=payload,
                transcript_revision="canonical",
                provider=detail["analysisModel"],
            )
            refreshed_detail = await asyncio.to_thread(self._meeting_store.detail, meeting_id)
            from src.meeting_finalizer import MeetingFinalizer

            await asyncio.to_thread(MeetingFinalizer._publish_global_transcript, detail, refreshed_detail, payload)
            ready = await asyncio.to_thread(self._meeting_store.transition, meeting_id, "ready")
            await to_thread_cancellation_barrier(
                compact_ready_meeting_audio, self._meeting_store, _wa().data_dir() / "meetings", meeting_id
            )
            await self.broadcast(meeting_state_event(ready))
            await self.broadcast(meeting_progress_event(meeting_id, "analysis", 1.0, "Meeting analysis ready"))
            import_job = await asyncio.to_thread(self._meeting_import_store.find_by_meeting_id, meeting_id)
            if import_job is not None and import_job.status == MeetingImportStatus.FINALIZING:
                import_job = await asyncio.to_thread(
                    self._meeting_import_store.transition,
                    import_job.id,
                    MeetingImportStatus.COMPLETED,
                    expected_status=MeetingImportStatus.FINALIZING,
                )
                await self._broadcast_meeting_import(import_job, 1.0, "Meeting import complete")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            current = await asyncio.to_thread(self._meeting_store.get, meeting_id)
            if current["state"] == "ready":
                # Canonical analysis already committed.  A later history/event
                # bookkeeping failure must not roll the Meeting backward.
                _wa().logger.exception("Post-ready Meeting analysis bookkeeping failed")
                try:
                    import_job = await asyncio.to_thread(self._meeting_import_store.find_by_meeting_id, meeting_id)
                    if import_job is not None and import_job.status == MeetingImportStatus.FINALIZING:
                        self.schedule_meeting_import(import_job.id)
                except Exception:
                    _wa().logger.exception("Ready Meeting import repair could not be scheduled")
                return
            error_code, error_message = _wa()._meeting_analysis_failure_details(exc)
            failed = await asyncio.to_thread(
                self._meeting_store.transition,
                meeting_id,
                "analysis_failed",
                error_code=error_code,
                error_message=error_message,
            )
            await self.broadcast(meeting_state_event(failed))
            import_job = await asyncio.to_thread(self._meeting_import_store.find_by_meeting_id, meeting_id)
            if import_job is not None and import_job.status == MeetingImportStatus.FINALIZING:
                import_job = await asyncio.to_thread(
                    self._meeting_import_store.mark_failed,
                    import_job.id,
                    error_code=error_code,
                    error_message=error_message,
                )
                await self._broadcast_meeting_import(import_job, 1.0, "Meeting import analysis failed")
