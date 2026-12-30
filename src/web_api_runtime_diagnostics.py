"""Recording state, hot-path tracer, overlay commands, DB transcript persistence, and runtime diagnostics."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC
from functools import partial
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from aiohttp import web

from src import desktop_notification
from src.api.transcript_routes import TranscriptView
from src.core.hot_path_tracer import HotPathTracer
from src.core.logging_setup import run_diagnostic_write
from src.core.provider_errors import ProviderTransportError
from src.core.state_machine import InvalidTransitionError, RecordingState
from src.core.ws_contracts import state_event
from src.data.job_store import JobClaimLost
from src.runtime.cancellation import to_thread_cancellation_barrier
from src.runtime.env_values import env_int
from src.runtime.shell_ipc import diagnostic_snapshot as shell_ipc_diagnostic_snapshot
from src.runtime.update_admission import update_admission_for
from src.web_api_models import TranscriptPersistenceError, TranscriptProjectionConflict, TranscriptRecord

_HOT_PATH_SUMMARY_LABELS = {
    "activation_received_to_final_text_observed_ms": "text visible",
    "hotkey_received_to_final_text_observed_ms": "hotkey to visible",
    "button_received_to_final_text_observed_ms": "button to visible",
    "stop_requested_to_final_text_observed_ms": "stop to visible",
    "provider_final_received_to_final_text_observed_ms": "provider to visible",
    "activation_received_to_mic_ready_ms": "mic ready",
    "activation_received_to_first_audible_audio_frame_ms": "audio ready",
    "hotkey_received_to_mic_ready_ms": "mic ready",
    "hotkey_received_to_first_audible_audio_frame_ms": "audio ready",
    "stop_requested_to_provider_final_received_ms": "final transcript",
    "stop_requested_to_first_paste_ms": "paste returned",
}
# The full pairwise report stays in the metrics store. Keep log metadata bounded.
_HOT_PATH_LOG_METRICS = (
    *_HOT_PATH_SUMMARY_LABELS,
    "stop_requested_to_encoder_tail_started_ms",
    "encoder_tail_started_to_encoder_tail_completed_ms",
    "encoder_tail_completed_to_request_started_ms",
    "stop_requested_to_request_started_ms",
    "request_started_to_first_request_chunk_sent_ms",
    "first_request_chunk_sent_to_last_request_chunk_sent_ms",
    "last_request_chunk_sent_to_response_headers_received_ms",
    "response_headers_received_to_first_response_chunk_received_ms",
    "first_response_chunk_received_to_provider_final_received_ms",
    "response_headers_received_to_provider_response_complete_ms",
    "provider_response_complete_to_provider_final_received_ms",
    "provider_final_received_to_post_processing_started_ms",
    "post_processing_started_to_post_processing_completed_ms",
    "post_processing_completed_to_first_paste_ms",
    "provider_final_received_to_first_paste_ms",
)


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiRuntimeDiagnosticsMixin:
    """Recording state, hot-path tracer, overlay commands, DB transcript persistence, and runtime diagnostics."""

    _hot_path_tracers: dict[str, HotPathTracer]
    _hot_path_reports_emitted: set[str]
    _metrics_persist_tasks: set[asyncio.Task]

    def _set_recording_state(self, target: RecordingState, *, context: str = "") -> None:
        try:
            event = self._recording_state_machine.transition(target)
            if event:
                _wa().logger.debug(
                    f"Recording state transition ({context or 'unknown'}): {event.source.value} -> {event.target.value}"
                )
                self._schedule_state_snapshot_broadcast()
        except InvalidTransitionError as exc:
            _wa().logger.debug(f"Ignoring invalid recording state transition ({context or 'unknown'}): {exc}")

    def _schedule_state_snapshot_broadcast(self) -> None:
        if self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(
                self._enqueue_state_snapshot_broadcast,
            )
        except RuntimeError:
            return

    def _enqueue_state_snapshot_broadcast(self) -> None:
        self._enqueue_control_broadcast(state_event(self.get_state()))

    def _start_hot_path_tracer(
        self,
        session_id: str,
        *,
        tauri_hotkey_marker: dict[str, Any] | None = None,
        start_request_timestamp_ns: int | None = None,
    ) -> None:
        tracer = HotPathTracer(session_id)
        if tauri_hotkey_marker is not None:
            tracer.bind_tauri_activation_received(tauri_hotkey_marker)
        else:
            activation_timestamp_ns = (
                int(start_request_timestamp_ns)
                if start_request_timestamp_ns is not None
                else _wa().time.perf_counter_ns()
            )
            # Direct REST/controller starts represent the button/API lane.  A
            # hotkey marker is created only from the validated Tauri callback.
            tracer.mark(
                "activation_received",
                timestamp_ns=activation_timestamp_ns,
            )
            tracer.mark("button_received", timestamp_ns=activation_timestamp_ns)
        tracer.mark(
            "start_request_dispatched",
            timestamp_ns=start_request_timestamp_ns,
        )
        with self._hot_path_lock:
            self._hot_path_tracers[session_id] = tracer
            self._hot_path_reports_emitted.discard(session_id)

    def _mark_hot_path(
        self,
        session_id: str | None,
        marker: str,
        *,
        timestamp_ns: int | None = None,
    ) -> None:
        if not session_id or not marker:
            return
        with self._hot_path_lock:
            tracer = self._hot_path_tracers.get(session_id)
            if not tracer or tracer.has_mark(marker):
                return
            tracer.mark(marker, timestamp_ns=timestamp_ns)

    def _hot_path_has_mark(self, session_id: str | None, marker: str) -> bool:
        if not session_id or not marker:
            return False
        with self._hot_path_lock:
            tracer = self._hot_path_tracers.get(session_id)
            return bool(tracer and tracer.has_mark(marker))

    def _emit_hot_path_report_once(
        self, session_id: str | None, *, required_marker: str | None = "first_paste"
    ) -> bool:
        if not session_id:
            return False
        report: dict[str, float] = {}
        with self._hot_path_lock:
            if session_id in self._hot_path_reports_emitted:
                return False
            tracer = self._hot_path_tracers.get(session_id)
            if not tracer:
                return False
            if not tracer.has_mark("activation_received"):
                return False
            if required_marker and not tracer.has_mark(required_marker):
                return False
            if not _wa().Config.DIAGNOSTIC_LOGGING_ENABLED:
                # Consume the report without computing it. A later stop callback
                # must not replay this paste after diagnostics are re-enabled.
                self._hot_path_reports_emitted.add(session_id)
                return False
            report = tracer.report()
            canonical_kpis = tracer.canonical_kpis()
            report.update(canonical_kpis)
            if report:
                self._hot_path_reports_emitted.add(session_id)
        if report:
            key_metrics = {key: report[key] for key in _HOT_PATH_LOG_METRICS if key in report}

            def format_timing(value: float) -> str:
                return f"{value / 1000.0:.2f} s" if value >= 1000.0 else f"{value:.0f} ms"

            summary = " · ".join(
                f"{label} {format_timing(report[key])}"
                for key, label in _HOT_PATH_SUMMARY_LABELS.items()
                if key in report
            )
            message = f"Live mic timing ({session_id[:8]})"
            if summary:
                message = f"{message} · {summary}"
            total_duration_ms = (
                report.get("activation_received_to_final_text_observed_ms")
                or report.get("activation_received_to_first_paste_ms")
                or report.get("hotkey_received_to_first_paste_ms")
                or max(report.values(), default=0.0)
            )
            self._emit_workflow_event(
                message=message,
                event="metrics.hot_path.reported",
                workflow="live_mic",
                stage="hot_path_report",
                component="web_api",
                session_id=session_id,
                record=self._current,
                milestone=True,
                outcome="success",
                duration_ms=total_duration_ms,
                meta={
                    **key_metrics,
                    "measurement_count": len(report),
                },
            )
            self._schedule_hot_path_metric_persist(session_id, report)
            return True
        return False

    def _schedule_hot_path_metric_persist(
        self,
        session_id: str,
        report: dict[str, float],
    ) -> None:
        if not _wa().Config.DIAGNOSTIC_LOGGING_ENABLED:
            return
        report_snapshot = dict(report)

        async def persist() -> None:
            if not _wa().Config.DIAGNOSTIC_LOGGING_ENABLED:
                return
            try:
                await asyncio.to_thread(
                    run_diagnostic_write,
                    self._latency_metrics_store.record,
                    session_id,
                    report_snapshot,
                )
            except Exception as exc:  # pragma: no cover - best effort persistence
                _wa().logger.warning(
                    "Failed to persist hot path timing for {} ({})", session_id[:8], type(exc).__name__
                )

        def start() -> None:
            if self._loop.is_closed():
                return
            task = self._loop.create_task(
                persist(),
                name=f"hot_path_metric_{session_id[:8]}",
            )
            self._metrics_persist_tasks.add(task)
            task.add_done_callback(self._metrics_persist_tasks.discard)

        try:
            # The paste worker has no running loop. Register tasks on the controller loop.
            self._loop.call_soon_threadsafe(start)
        except RuntimeError, ValueError:
            return

    async def _wait_for_pending_metric_writes(self, timeout_seconds: float = 2.0) -> int:
        # Include registrations queued just before shutdown in the snapshot.
        await asyncio.sleep(0)
        tasks = {task for task in self._metrics_persist_tasks if not task.done()}
        if not tasks:
            return 0
        done, pending = await asyncio.wait(
            tasks,
            timeout=max(0.0, float(timeout_seconds)),
        )
        if done:
            await asyncio.gather(*done, return_exceptions=True)
        return len(pending)

    def _clear_hot_path_tracer(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._hot_path_lock:
            self._hot_path_tracers.pop(session_id, None)
            self._hot_path_reports_emitted.discard(session_id)

    def _spawn_detached(self, coro: Awaitable[Any], *, name: str) -> asyncio.Future[Any] | None:
        """Schedule work whose lifetime is owned by the controller."""

        return self._detached_task_supervisor.spawn(coro, name=name)

    def _spawn_detached_threadsafe(
        self,
        factory: Callable[[], Awaitable[Any]],
        *,
        name: str,
    ) -> bool:
        """Submit owned work from either the controller loop or a worker thread."""

        return self._detached_task_supervisor.submit(
            self._loop,
            factory,
            name=name,
        )

    async def _wait_for_detached_tasks(self, timeout_seconds: float = 2.0) -> int:
        return await self._detached_task_supervisor.drain(
            timeout_seconds=timeout_seconds,
        )

    def _schedule_overlay_command(
        self,
        name: str,
        command: Callable[[], Any],
        *,
        session_id: str | None = None,
    ) -> asyncio.Task[None] | None:
        """Run native overlay shell IPC off the live mic hot path.

        Tauri overlay commands can involve a named-pipe roundtrip, monitor lookup,
        and first WebView wakeup. Keeping them sequential preserves visual state
        ordering without delaying microphone startup or stop handling.
        """
        marker_prefix = f"overlay_{name}"
        self._mark_hot_path(session_id, f"{marker_prefix}_scheduled")

        async def _run() -> None:
            started = _wa().time.monotonic()
            response: Any = None
            try:
                self._mark_hot_path(session_id, f"{marker_prefix}_started")
                async with self._overlay_lock:
                    # A successor can abort while its initializing window is
                    # owned natively but _session_id still names its predecessor.
                    # Session-bound hides carry the authoritative native fence.
                    if (
                        name not in {"initializing", "hide"}
                        and session_id is not None
                        and self._session_id not in {None, session_id}
                    ):
                        return
                    response = await asyncio.to_thread(command)
                if isinstance(response, dict) and response.get("success") is not True:
                    self._mark_hot_path(session_id, f"{marker_prefix}_failed")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._mark_hot_path(session_id, f"{marker_prefix}_failed")
                _wa().logger.debug(f"Overlay command '{name}' failed: {exc}")
            finally:
                self._mark_hot_path(session_id, f"{marker_prefix}_done")
                duration_ms = (_wa().time.monotonic() - started) * 1000.0
                shell_ipc_total_ms = None
                if isinstance(response, dict):
                    timings = response.get("timingsMs")
                    if isinstance(timings, dict):
                        raw_total = timings.get("total")
                        if isinstance(raw_total, (int, float)):
                            shell_ipc_total_ms = float(raw_total)
                if duration_ms >= 75.0 or (shell_ipc_total_ms or 0.0) >= 75.0:
                    shell_ipc_part = (
                        f" shellIpcTotalMs={shell_ipc_total_ms:.1f}" if shell_ipc_total_ms is not None else ""
                    )
                    _wa().logger.debug(f"Overlay command '{name}' took {duration_ms:.1f}ms{shell_ipc_part}")

        def _create_task() -> asyncio.Task[None]:
            task = self._loop.create_task(_run(), name=f"overlay_{name}")
            self._overlay_tasks.add(task)
            task.add_done_callback(self._overlay_tasks.discard)
            return task

        try:
            running_loop = asyncio.get_running_loop()
            if running_loop is self._loop:
                return _create_task()
            elif self._loop.is_running():
                self._loop.call_soon_threadsafe(_create_task)
                return None
            else:
                task = running_loop.create_task(_run(), name=f"overlay_{name}")
                self._overlay_tasks.add(task)
                task.add_done_callback(self._overlay_tasks.discard)
                return task
        except RuntimeError:
            if self._loop.is_running():
                self._loop.call_soon_threadsafe(_create_task)
                return None
            else:
                try:
                    command()
                except Exception as exc:
                    _wa().logger.debug(f"Overlay command '{name}' failed: {exc}")
                return None

    def _show_initializing_overlay_async(self, *, session_id: str | None = None) -> None:
        self._schedule_overlay_command(
            "initializing",
            lambda: _wa().show_initializing_overlay(owner_id=session_id),
            session_id=session_id,
        )

    def _show_recording_overlay_async(self, *, session_id: str | None = None) -> None:
        self._schedule_overlay_command(
            "recording",
            lambda: _wa().show_recording_overlay(owner_id=session_id),
            session_id=session_id,
        )

    def _show_transcribing_overlay_async(self, *, session_id: str | None = None) -> None:
        self._schedule_overlay_command(
            "transcribing",
            lambda: _wa().show_transcribing_overlay(owner_id=session_id),
            session_id=session_id,
        )

    def _show_error_overlay_async(
        self,
        *,
        session_id: str | None = None,
        error_category: str | None = None,
        auto_hide_seconds: float = 4.0,
    ) -> None:
        self._schedule_overlay_command(
            "error",
            lambda: _wa().show_error_overlay(owner_id=session_id, error_category=error_category),
            session_id=session_id,
        )
        if auto_hide_seconds > 0:

            async def _auto_hide() -> None:
                await asyncio.sleep(auto_hide_seconds)
                self._hide_recording_overlay_async(session_id=session_id)

            def _schedule_auto_hide() -> None:
                task = self._loop.create_task(_auto_hide(), name="overlay_error_auto_hide")
                self._overlay_tasks.add(task)
                task.add_done_callback(self._overlay_tasks.discard)

            try:
                running_loop = asyncio.get_running_loop()
                if running_loop is self._loop:
                    _schedule_auto_hide()
                elif self._loop.is_running():
                    self._loop.call_soon_threadsafe(_schedule_auto_hide)
            except RuntimeError:
                if self._loop.is_running():
                    self._loop.call_soon_threadsafe(_schedule_auto_hide)

    def _has_notified_live_mic_failure(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        notified = getattr(self, "_live_mic_error_notified_sessions", None)
        return isinstance(notified, set) and session_id in notified

    def _notify_live_mic_failure_async(
        self,
        *,
        session_id: str | None,
        error_category: str,
    ) -> None:
        """Surface a Live Mic failure via the native overlay and Windows desktop toast."""
        notified = getattr(self, "_live_mic_error_notified_sessions", None)
        if not isinstance(notified, set):
            notified = set()
            self._live_mic_error_notified_sessions = notified
        if session_id:
            if session_id in notified:
                return
            if len(notified) >= 64:
                notified.clear()
            notified.add(session_id)

        try:
            self._show_error_overlay_async(
                session_id=session_id,
                error_category=error_category,
            )
        except Exception as exc:
            _wa().logger.debug("Live mic error overlay dispatch skipped: {}", type(exc).__name__)
        event_id = f"live-mic-error:{session_id}" if session_id else f"live-mic-error:{uuid4().hex}"

        def _spawn_toast() -> None:
            self._spawn_detached(
                _wa().request_live_mic_error_notification(event_id, error_category),
                name="live_mic_error_notification",
            )

        loop = getattr(self, "_loop", None)
        if loop is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
            if running_loop is loop:
                _spawn_toast()
            elif loop.is_running():
                loop.call_soon_threadsafe(_spawn_toast)
        except RuntimeError:
            if loop.is_running():
                loop.call_soon_threadsafe(_spawn_toast)

    def _notify_dictation_insertion_skipped(self, reason: str) -> None:
        """Queue a best-effort background notice from the controller or insertion worker."""
        if not desktop_notification.is_dictation_insertion_skip_reason(reason):
            return
        try:
            self._spawn_detached_threadsafe(
                lambda: desktop_notification.request_dictation_insertion_skipped_notification(reason),
                name="dictation_insertion_skipped_notification",
            )
        except Exception:
            # Optional delivery must never change the outcome of an insertion.
            return

    def _hide_recording_overlay_async(self, *, session_id: str | None = None) -> None:
        # A successor's initializing overlay is shown before _session_id changes.
        # The native owner fence must therefore accompany the queued hide even
        # after the dispatch-time controller check accepted the older session.
        self._schedule_overlay_command(
            "hide",
            lambda: _wa().hide_recording_overlay(expected_owner_id=session_id),
            session_id=session_id,
        )

    def _load_transcripts_from_db(self) -> None:
        """Initialize database-backed history without loading all metadata into RAM."""
        _wa().logger.info("Transcript history ready (database-backed pagination enabled)")

    @staticmethod
    def _record_from_persisted_data(data: dict[str, Any]) -> TranscriptRecord:
        return TranscriptRecord(
            id=str(data.get("id", "") or ""),
            title=str(data.get("title", "") or ""),
            date=str(data.get("date", "") or ""),
            duration=str(data.get("duration", "") or ""),
            status=data.get("status", "completed"),
            type=data.get("type", "mic"),
            language=str(data.get("language", "") or ""),
            step=str(data.get("step", "") or ""),
            source_url=str(data.get("sourceUrl", "") or ""),
            channel=str(data.get("channel", "") or ""),
            thumbnail_url=str(data.get("thumbnailUrl", "") or ""),
            content=str(data.get("content", "") or ""),
            created_at=str(data.get("createdAt", "") or ""),
            updated_at=str(data.get("updatedAt", "") or ""),
            processing_started_at=str(data.get("processingStartedAt", "") or ""),
            summary=str(data.get("summary", "") or ""),
            summary_format=str(data.get("summaryFormat", "") or "markdown"),
            summary_status=data.get("summaryStatus", "idle"),
            summary_error=str(data.get("summaryError", "") or ""),
            summary_updated_at=str(data.get("summaryUpdatedAt", "") or ""),
            media_error=str(data.get("mediaError", "") or ""),
            _preview=str(data.get("preview", "") or data.get("_previewText", "") or ""),
            _content_loaded=True,
            _summary_loaded=True,
        )

    def _transcript_persistence_lock(self, transcript_id: str) -> asyncio.Lock:
        lock = self._transcript_persistence_locks.get(transcript_id)
        if lock is None:
            lock = asyncio.Lock()
            self._transcript_persistence_locks[transcript_id] = lock
        return lock

    async def _transition_terminal_parent_to_db_async(self, record: TranscriptRecord) -> bool:
        """CAS one terminal intent without overwriting a terminal winner."""

        if record._queued_stop is not None and record.status == "stopped":
            # The same job ID can already be processing another checkpoint
            # resume. Check the canceled revision inside the queue writer.
            try:
                async with self._transcript_persistence_lock(record.id):
                    saved = await to_thread_cancellation_barrier(
                        self._job_store.project_canceled_parent,
                        record._queued_stop,
                        save_parent=partial(
                            _wa().db.stop_queued_parent,
                            transcript_id=record.id,
                            kind=record.type,
                            updated_at=record.updated_at,
                        ),
                    )
            except Exception as exc:
                _wa().logger.warning("Queued stop projection deferred (error_type={})", type(exc).__name__)
                return False
            if not saved:
                self._discard_job_claim(record)
            return saved

        return await self._save_transcript_to_db_async(
            record,
            terminal_parent_transition=True,
        )

    async def _save_transcript_to_db_async(
        self,
        record: TranscriptRecord,
        *,
        require_success: bool = False,
        terminal_parent_transition: bool = False,
        deletion_revision: str | None = None,
    ) -> bool:
        """Persist a transcript off-loop, retrying brief SQLite write failures."""
        last_error: Exception | None = None
        async with self._transcript_persistence_lock(record.id):
            if record.id in self._deleted_transcript_ids:
                _wa().logger.debug(f"Skipping persistence for deleted transcript: {record.id}")
                return False
            for attempt, delay in enumerate(_wa()._TRANSCRIPT_PERSIST_RETRY_DELAYS, start=1):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    snapshot = record.to_public(include_content=True)
                    retry = record._queued_retry if record.status == "processing" else None
                    if deletion_revision is not None or retry is not None:
                        updated = await to_thread_cancellation_barrier(
                            self._job_store.project_inactive_parent,
                            record.id,
                            queued=retry if deletion_revision is None else None,
                            save_parent=partial(
                                _wa().db.save_media_control, record=snapshot, deletion_revision=deletion_revision
                            ),
                        )
                        if not updated:
                            if deletion_revision is not None:
                                raise TranscriptProjectionConflict(record.id)
                            if self._get_history_record(record.id) is record:
                                self._remove_from_history(record.id)
                            return False
                    elif terminal_parent_transition:
                        guard = (
                            partial(self._job_store.guard_running_write, record.id, record._job_claim)
                            if record._job_claim is not None
                            else None
                        )
                        updated = await to_thread_cancellation_barrier(
                            _wa().db.save_transcript_terminal_transition,
                            snapshot,
                            write_guard=guard,
                        )
                        if not updated:
                            raise TranscriptPersistenceError(
                                "Terminal transcript parent has a conflicting or missing durable state"
                            )
                    else:
                        await asyncio.to_thread(_wa().db.save_transcript, snapshot)
                    record._persistence_failed = False
                    return True
                except JobClaimLost:
                    self._discard_job_claim(record)
                    return False
                except TranscriptProjectionConflict:
                    raise
                except Exception as exc:
                    last_error = exc
                    if attempt < len(_wa()._TRANSCRIPT_PERSIST_RETRY_DELAYS):
                        _wa().logger.warning(
                            "Transcript save attempt {} failed for {}: {}",
                            attempt,
                            record.id,
                            exc,
                        )

        record._persistence_failed = True
        message = f"Failed to save transcript to database: {last_error}"
        _wa().logger.error(message)
        if require_success:
            raise TranscriptPersistenceError(message) from last_error
        return False

    @staticmethod
    def _reconcile_summary_write(
        transcript_id: str,
        *,
        previous: tuple[str, str],
        status: str,
        revision: str,
        summary: str,
        summary_format: str,
        error: str,
        step: str,
    ) -> Literal["confirmed", "unchanged", "missing", "conflict", "unknown"]:
        """Resolve an ambiguous SQLite response on a worker, without another generation."""
        try:
            saved = _wa().db.get_transcript_or_raise(transcript_id)
        except Exception as exc:
            _wa().logger.warning("Cannot confirm summary write (error_type={})", type(exc).__name__)
            return "unknown"
        if not saved or saved["step"] == "Deleting":
            return "missing"
        if saved["status"] != "completed":
            return "conflict"
        current = (saved["summaryStatus"], saved["summaryUpdatedAt"])
        if current == (status, revision):
            if (
                saved["summary"] == summary
                and saved["summaryFormat"] == summary_format
                and saved["summaryError"] == error
                and saved["step"] == step
            ):
                return "confirmed"
            return "conflict"
        return "unchanged" if current == previous else "conflict"

    async def _save_transcript_summary_state_async(
        self,
        record: TranscriptRecord,
        *,
        include_summary: bool = False,
        require_success: bool = False,
        expected_summary: tuple[str, str] | None = None,
    ) -> bool:
        """Retry only the staged summary write, never recreate its completed parent."""
        last_error: Exception | None = None
        guard: dict[str, Any] = {}
        if expected_summary is not None:
            guard = {"expected_summary": expected_summary, "revision": record.summary_updated_at}
        async with self._transcript_persistence_lock(record.id):
            for delay in _wa()._TRANSCRIPT_PERSIST_RETRY_DELAYS:
                if delay:
                    await asyncio.sleep(delay)
                if self.transcript_was_deleted(record.id, include_pending=True):
                    return False
                try:
                    updated = await asyncio.to_thread(
                        _wa().db.update_transcript_summary_state,
                        record.id,
                        status=record.summary_status,
                        error=record.summary_error,
                        summary=record.summary if include_summary else None,
                        summary_format=record.summary_format if include_summary else None,
                        step=record.step,
                        **guard,
                    )
                except Exception as exc:
                    last_error = exc
                    continue
                if updated:
                    return True
                if expected_summary is not None and record.summary_status == "pending" and last_error is None:
                    # A clean admission miss never authorizes a paid call.
                    return False
                break

            if expected_summary is not None:
                # A lost acknowledgement and a competing writer both make a
                # second CAS miss. Only our exact revision can prove success.
                result = await asyncio.to_thread(
                    self._reconcile_summary_write,
                    record.id,
                    previous=expected_summary,
                    status=record.summary_status,
                    revision=record.summary_updated_at,
                    summary=record.summary,
                    summary_format=record.summary_format,
                    error=record.summary_error,
                    step=record.step,
                )
                if result != "unchanged":
                    return result == "confirmed"

        message = "Could not save the summary. Please try again."
        if expected_summary is None:
            message = f"Failed to save transcript summary state: {last_error}"
        _wa().logger.error("Summary state write failed ({})", type(last_error).__name__ if last_error else "no update")
        if require_success:
            raise TranscriptPersistenceError(message) from last_error
        return False

    def _add_to_history(self, record: TranscriptRecord) -> None:
        """Insert a transcript into the bounded runtime cache and index it by ID."""
        if record.id:
            self._history = [item for item in self._history if item.id != record.id]
        self._history.insert(0, record)
        if record.id:
            self._history_by_id[record.id] = record

        while len(self._history) > self._history_cache_limit:
            evict_index = next(
                (
                    index
                    for index in range(len(self._history) - 1, -1, -1)
                    if self._history[index].id not in self._running_tasks
                    and self._history[index].status not in ("processing", "recording")
                ),
                None,
            )
            if evict_index is None:
                break
            evicted = self._history.pop(evict_index)
            if self._history_by_id.get(evicted.id) is evicted:
                self._history_by_id.pop(evicted.id, None)

    def _remove_from_history(self, transcript_id: str) -> TranscriptRecord | None:
        """Remove a transcript from history and index; return removed record."""
        rec = self._history_by_id.pop(transcript_id, None)
        if not rec:
            return None
        for i, item in enumerate(self._history):
            if item.id == transcript_id:
                self._history.pop(i)
                break
        return rec

    def _get_history_record(self, transcript_id: str) -> TranscriptRecord | None:
        """Get a transcript by ID from the history index."""
        return self._history_by_id.get(transcript_id)

    def has_transcript_record(self, transcript_id: str) -> bool:
        """Report whether the in-memory history still knows this transcript."""
        return self._get_history_record(transcript_id) is not None

    def transcript_was_deleted(self, transcript_id: str, *, include_pending: bool = False) -> bool:
        """Check committed deletion, optionally including requests waiting for a job or write lock."""
        return transcript_id in self._deleted_transcript_ids or (
            include_pending and transcript_id in self._deleting_transcript_ids
        )

    @property
    def transcript_history_path(self) -> Path:
        """History used to recover podcast retry IDs and order completion against deletion."""
        return _wa().db._DB_PATH

    async def transcript_view(self, transcript_id: str, *, durable: bool = False) -> TranscriptView | None:
        """Read content without UI-only details. Paid decisions require confirmed storage state."""
        source = await self._read_transcript_source(transcript_id, durable=durable)
        if source is None:
            return None
        record = self._record_from_persisted_data(source) if isinstance(source, dict) else source
        return TranscriptView(
            id=transcript_id,
            title=record.title,
            content=record.content_text(),
            summary=record.summary,
            summary_format=record.summary_format or "markdown",
            summary_status=record.summary_status or "idle",
            summary_running=self._summary_running(transcript_id),
            summary_updated_at=record.summary_updated_at,
            status=record.status,
            date=record.date,
            created_at=record.created_at,
            duration=record.duration,
        )

    def _has_background_processing(self) -> bool:
        return any(
            task is not None and not task.done()
            for task in (*self._running_tasks.values(), *self._live_mic_finalizer_tasks)
        )

    async def get_update_readiness(self) -> dict[str, Any]:
        """Return no transcript, audio owner, meeting details or process identifiers."""

        admission = update_admission_for(self)
        activity_generation = admission.idle_generation
        if activity_generation is None:
            return {"idle": False, "revision": None}

        def idle_generation() -> int | None:
            if self._meeting_store.active() is not None:
                return None
            return self._audio_admission_store.idle_generation()

        generation = await asyncio.to_thread(idle_generation)
        busy = (
            generation is None
            or admission.idle_generation != activity_generation
            or self._shutting_down
            or self._is_listening
            or self._is_stopping
            or self._pending_live_mic_start is not None
            or self._live_mic_start_in_progress_generation is not None
            or self._pending_live_mic_native_cleanup is not None
            or self._voice_enrollment_active
            or self._meeting_device_test_active
            or self._live_transcribing_visible
            or self._recording_state_machine.state
            not in {RecordingState.IDLE, RecordingState.COMPLETED, RecordingState.FAILED}
            # A timed-out enqueue still owns its source until the exact job
            # commit is reconciled, even with no worker in _running_tasks.
            or bool(self._uncertain_job_commits)
            or self._has_background_processing()
            or any(
                not task.done()
                for tasks in (
                    self._summary_tasks,
                    self._meeting_tasks,
                    self._meeting_import_tasks,
                    self._meeting_import_upload_tasks,
                )
                for task in tasks.values()
            )
        )
        if busy:
            return {"idle": False, "revision": None}
        # A restarted controller or even a short recording invalidates the
        # previous snapshot. Neither can be inferred from a tray badge.
        revision = hashlib.sha256(f"{self._audio_controller_id}:{generation}".encode()).hexdigest()
        return {"idle": True, "revision": revision}

    def get_state(self) -> dict[str, Any]:
        # Snapshot the words and their sequence together. A final can arrive
        # on another thread before its WebSocket notification reaches the UI.
        with self._current_lock:
            current = self._current
            current_view = None
            if current is not None:
                current_view = current.to_public(include_content=True)
                current_view["finalSequence"] = current.live_final_sequence
        recording_state = self._recording_state_machine.state
        pending_fallback_event: dict[str, Any] | None = None
        pending_fallback = self._pending_post_processing_fallback_event
        if pending_fallback is not None:
            expires_at, event = pending_fallback
            if _wa().time.monotonic() <= expires_at:
                pending_fallback_event = dict(event)
            else:
                self._pending_post_processing_fallback_event = None
        return {
            "listening": self._is_listening,
            "micStartPending": self._pending_live_mic_start is not None,
            "nativeCleanupPending": self._pending_live_mic_native_cleanup is not None,
            "voiceEnrollmentActive": bool(self._voice_enrollment_active),
            "status": self._status,
            "inputWarning": self._mic_input_warning,
            "inputWarningCode": self._mic_input_warning_code,
            "inputWarningActions": [dict(item) for item in self._mic_input_warning_actions],
            "current": current_view,
            "sessionId": self._session_id,
            "backgroundProcessing": self._has_background_processing(),
            "recordingState": recording_state.value,
            "transcribing": bool(self._live_transcribing_visible),
            "pendingPostProcessingFallback": pending_fallback_event,
        }

    def _runtime_status_snapshot(self) -> dict[str, Any]:
        """Cheap live status shared by health and the full diagnostic inventory."""
        recording_state = self._recording_state_machine.state
        host = _wa().os.getenv(_wa()._WEB_HOST_ENV, "127.0.0.1")
        port = env_int(_wa()._WEB_PORT_ENV, 8765, minimum=1, maximum=65535)
        return {
            "version": _wa().app_version(),
            "apiVersion": _wa()._API_VERSION,
            "workerVersion": _wa().os.getenv(_wa()._WORKER_VERSION_ENV, _wa()._API_VERSION),
            "runtimeMode": _wa().os.getenv(_wa()._RUNTIME_MODE_ENV, "python-web"),
            "pid": _wa().os.getpid(),
            "host": host,
            "port": port,
            "startedAt": self._started_at_iso,
            "uptimeSeconds": max(0.0, _wa().time.monotonic() - self._started_at_monotonic),
            "activeSession": self._session_id,
            "recordingState": recording_state.value,
        }

    def get_runtime_info(self) -> dict[str, Any]:
        return {
            **self._runtime_status_snapshot(),
            "launchKind": _wa().os.getenv(_wa()._BACKEND_LAUNCH_KIND_ENV, "python-module"),
            "dataDir": str(_wa().data_dir()),
            "downloadsDir": str(self._downloads_dir),
            "logsDir": str(_wa().logs_dir()),
            "capabilities": {
                "rest": True,
                "websocket": True,
                "liveMic": True,
                "fileTranscription": True,
                "youtubeTranscription": True,
                "exports": ["pdf", "docx"],
                "localStt": bool(_wa().Config.ONNX_MODEL),
            },
            "featureFlags": {
                **_wa()._runtime_feature_flags(),
                "micAlwaysOn": bool(_wa().Config.MIC_ALWAYS_ON),
                "micPostRecordingPrewarmSeconds": self._post_recording_mic_prewarm_seconds(),
                "sessionTokenRequired": _wa()._session_token_required(),
                "validateWsContracts": bool(self._validate_ws_contracts),
            },
            "startup": {
                "transcriptsLoaded": bool(self._transcripts_loaded),
                "deviceMonitor": "running" if self._device_monitor_enabled else "disabled",
            },
        }

    def get_audio_diagnostics(self) -> dict[str, Any]:
        rust_native_endpoint_inventory = self._rust_native_endpoint_inventory_diagnostics()
        return {
            "apiVersion": _wa()._API_VERSION,
            "runtimeMode": _wa().os.getenv(_wa()._RUNTIME_MODE_ENV, "python-web"),
            "pid": _wa().os.getpid(),
            "recordingState": self._recording_state_machine.state.value,
            "featureFlags": _wa()._runtime_feature_flags(),
            "provider": {
                "configured": str(_wa().Config.DEFAULT_STT_SERVICE or ""),
                "active": self._active_provider,
                "sonioxMode": str(_wa().Config.SONIOX_MODE or ""),
            },
            "microphone": {
                "configuredDevice": str(_wa().Config.MIC_DEVICE or "default"),
                "favoriteMic": str(_wa().Config.FAVORITE_MIC or ""),
                "favoriteMicConfigured": bool((_wa().Config.FAVORITE_MIC or "").strip()),
                "micAlwaysOn": bool(_wa().Config.MIC_ALWAYS_ON),
                "postRecordingPrewarmSeconds": self._post_recording_mic_prewarm_seconds(),
                "idlePrewarmActive": bool(self._mic_prewarm.is_active),
                "prebufferMs": int(getattr(_wa().Config, "MIC_PREBUFFER_MS", 0) or 0),
                "deviceMonitor": self._device_monitor.diagnostic_snapshot() if self._device_monitor_enabled else None,
                "nativeDeviceEvents": self._native_device_event_status_diagnostics(),
                "nativeEndpointMapping": self._native_endpoint_mapping_diagnostics(
                    rust_inventory=rust_native_endpoint_inventory,
                ),
                "rustNativeEndpointInventory": rust_native_endpoint_inventory,
                "rustAudioProbe": self._rust_audio_probe_diagnostics(
                    rust_inventory=rust_native_endpoint_inventory,
                ),
                "rustAudioFallbackCircuit": _wa()._rust_audio_fallback_circuit_diagnostics(),
                "prewarm": self._prewarm_diagnostics(),
                "activeCapture": self._active_audio_diagnostics(),
            },
            "watchdog": {
                "enabled": self._mic_watchdog_interval_seconds > 0,
                "intervalSeconds": self._mic_watchdog_interval_seconds,
                "callbackGapSeconds": self._mic_watchdog_callback_gap_seconds,
                "taskRunning": bool(self._mic_watchdog_task is not None and not self._mic_watchdog_task.done()),
                "lastWarning": self._mic_watchdog_last_warning_diagnostics(),
            },
            "textInjection": {
                "method": str(getattr(_wa().Config, "INJECT_METHOD", "auto") or "auto"),
                "disabled": bool(getattr(_wa().Config, "DISABLE_TEXT_INJECTION", False)),
                "pastePreDelayMs": getattr(_wa().Config, "PASTE_PRE_DELAY_MS", None),
                "pasteRestoreDelayMs": getattr(_wa().Config, "PASTE_RESTORE_DELAY_MS", None),
                "shellIpc": shell_ipc_diagnostic_snapshot(),
            },
            "runtimeImports": _wa()._audio_diagnostic_import_status(),
        }

    def get_health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "ready": True,
            **self._runtime_status_snapshot(),
        }

    def record_frontend_ready(self, payload: dict[str, Any], request: web.Request) -> dict[str, Any]:
        def _string_or_none(value: Any, *, max_len: int = 512) -> str | None:
            if not isinstance(value, str):
                return None
            value = value.strip()
            if not value:
                return None
            return value[:max_len]

        received_at = _wa().datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        entry = {
            "receivedAt": received_at,
            "receivedAtUptimeSeconds": max(0.0, _wa().time.monotonic() - self._started_at_monotonic),
            "runtimeMode": _wa().os.getenv(_wa()._RUNTIME_MODE_ENV, "python-web"),
            "pid": _wa().os.getpid(),
            "tauriRuntime": bool(payload.get("tauriRuntime")),
            "backendBaseUrl": _string_or_none(payload.get("backendBaseUrl")),
            "locationOrigin": _string_or_none(payload.get("locationOrigin")),
            "path": _string_or_none(payload.get("path"), max_len=256),
            "origin": _string_or_none(request.headers.get("Origin")),
            "userAgent": _string_or_none(request.headers.get("User-Agent"), max_len=256),
        }
        with self._frontend_ready_lock:
            self._frontend_ready = entry
        return self.get_frontend_ready()

    def get_frontend_ready(self) -> dict[str, Any]:
        with self._frontend_ready_lock:
            last_seen = dict(self._frontend_ready) if self._frontend_ready else None
        return {
            "apiVersion": _wa()._API_VERSION,
            "ready": last_seen is not None,
            "lastSeen": last_seen,
        }

    def record_frontend_performance(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Record privacy-minimal Long Tasks API aggregates from the main WebView.

        Only monotonic sequence/timing numbers cross this boundary.  The
        frontend deliberately omits entry names, URLs, DOM attribution, text,
        and route data.  A bounded event ring permits an AutoResearch caller to
        calculate a real interaction delta instead of treating an unmeasured
        guard as zero.
        """

        source_instance_id = str(payload["sourceInstanceId"])
        received_at_uptime_seconds = max(
            0.0,
            _wa().time.monotonic() - self._started_at_monotonic,
        )
        with self._frontend_performance_lock:
            state = self._frontend_performance
            if state is None or state["sourceInstanceId"] != source_instance_id:
                self._frontend_performance_events.clear()
                state = {
                    "sourceInstanceId": source_instance_id,
                    "observerSupported": bool(payload["observerSupported"]),
                    "windowStartedAtMs": float(payload["windowStartedAtMs"]),
                    "observedAtMs": float(payload["observedAtMs"]),
                    "receivedAtUptimeSeconds": received_at_uptime_seconds,
                    "cumulativeCount": 0,
                    "cumulativeTotalDurationMs": 0.0,
                    "cumulativeMaxDurationMs": 0.0,
                    "lastSequence": 0,
                    "droppedEntries": 0,
                    "sequenceGaps": 0,
                    "heartbeatSequence": 0,
                    "heartbeatObservedAtMs": None,
                    "heartbeatReceivedAtUptimeSeconds": None,
                    "lastRequestedHeartbeatSequence": 0,
                    "lastRequestedHeartbeatAfterObservedAtMs": 0.0,
                }
                self._frontend_performance = state

            state["observerSupported"] = bool(payload["observerSupported"])
            observed_at_ms = float(payload["observedAtMs"])
            state["observedAtMs"] = max(
                float(state["observedAtMs"]),
                observed_at_ms,
            )
            state["receivedAtUptimeSeconds"] = received_at_uptime_seconds
            # The frontend reports a cumulative count so replaying a request
            # after a lost HTTP response remains idempotent.
            state["droppedEntries"] = max(
                int(state["droppedEntries"]),
                int(payload["droppedEntries"]),
            )
            for item in payload["entries"]:
                sequence = int(item["sequence"])
                if sequence <= int(state["lastSequence"]):
                    continue
                if sequence > int(state["lastSequence"]) + 1:
                    state["sequenceGaps"] += sequence - int(state["lastSequence"]) - 1
                event = {
                    "sequence": sequence,
                    "startTimeMs": float(item["startTimeMs"]),
                    "durationMs": float(item["durationMs"]),
                }
                self._frontend_performance_events.append(event)
                state["lastSequence"] = sequence
                state["cumulativeCount"] += 1
                state["cumulativeTotalDurationMs"] += event["durationMs"]
                state["cumulativeMaxDurationMs"] = max(
                    float(state["cumulativeMaxDurationMs"]),
                    event["durationMs"],
                )
            heartbeat_sequence = int(payload["heartbeatSequence"])
            if (
                heartbeat_sequence > int(state["heartbeatSequence"])
                and heartbeat_sequence <= int(state["lastRequestedHeartbeatSequence"])
                and observed_at_ms > float(state["lastRequestedHeartbeatAfterObservedAtMs"])
            ):
                state["heartbeatSequence"] = heartbeat_sequence
                state["heartbeatObservedAtMs"] = observed_at_ms
                state["heartbeatReceivedAtUptimeSeconds"] = received_at_uptime_seconds

        return self.get_frontend_performance()

    def get_frontend_performance(
        self,
        *,
        after_sequence: int | None = None,
        source_instance_id: str | None = None,
    ) -> dict[str, Any]:
        with self._frontend_performance_lock:
            state = dict(self._frontend_performance) if self._frontend_performance else None
            events = [dict(item) for item in self._frontend_performance_events]

        if state is None:
            return {
                "apiVersion": _wa()._API_VERSION,
                "available": False,
                "reason": "not_reported",
                "observerSupported": None,
                "sourceInstanceId": None,
                "window": None,
            }
        if source_instance_id and source_instance_id != state["sourceInstanceId"]:
            return {
                "apiVersion": _wa()._API_VERSION,
                "available": False,
                "reason": "source_instance_changed",
                "observerSupported": bool(state["observerSupported"]),
                "sourceInstanceId": str(state["sourceInstanceId"]),
                "window": None,
            }

        query_after = max(0, int(after_sequence)) if after_sequence is not None else None
        selected = [item for item in events if item["sequence"] > query_after] if query_after is not None else events
        earliest_retained = int(events[0]["sequence"]) if events else None
        truncated = bool(
            query_after is not None and earliest_retained is not None and query_after < earliest_retained - 1
        )
        total_duration_ms = sum(float(item["durationMs"]) for item in selected)
        max_duration_ms = max(
            (float(item["durationMs"]) for item in selected),
            default=0.0,
        )
        return {
            "apiVersion": _wa()._API_VERSION,
            "available": True,
            "reason": None,
            "observerSupported": bool(state["observerSupported"]),
            "sourceInstanceId": str(state["sourceInstanceId"]),
            "window": {
                "startedAtFrontendUptimeMs": round(float(state["windowStartedAtMs"]), 3),
                "observedAtFrontendUptimeMs": round(float(state["observedAtMs"]), 3),
                "receivedAtUptimeSeconds": round(
                    float(state["receivedAtUptimeSeconds"]),
                    3,
                ),
                "queryAfterSequence": query_after,
                "count": len(selected),
                "cumulativeCount": int(state["cumulativeCount"]),
                "maxDurationMs": round(max_duration_ms, 3),
                "totalDurationMs": round(total_duration_ms, 3),
                "lastSequence": int(state["lastSequence"]),
                "droppedEntries": int(state["droppedEntries"]),
                "sequenceGaps": int(state["sequenceGaps"]),
                "retainedEntries": len(events),
                "heartbeatSequence": int(state["heartbeatSequence"]),
                "heartbeatObservedAtFrontendUptimeMs": (
                    round(float(state["heartbeatObservedAtMs"]), 3)
                    if state["heartbeatObservedAtMs"] is not None
                    else None
                ),
                "heartbeatReceivedAtUptimeSeconds": (
                    round(float(state["heartbeatReceivedAtUptimeSeconds"]), 3)
                    if state["heartbeatReceivedAtUptimeSeconds"] is not None
                    else None
                ),
                "truncated": truncated,
            },
        }

    def request_frontend_performance_flush(
        self,
        source_instance_id: str,
    ) -> dict[str, Any] | None:
        requested_at = max(0.0, _wa().time.monotonic() - self._started_at_monotonic)
        with self._frontend_performance_lock:
            state = self._frontend_performance
            if state is None or state["sourceInstanceId"] != source_instance_id:
                return None
            heartbeat_sequence = int(state["lastRequestedHeartbeatSequence"]) + 1
            state["lastRequestedHeartbeatSequence"] = heartbeat_sequence
            requested_after_observed_at_ms = float(state["observedAtMs"])
            state["lastRequestedHeartbeatAfterObservedAtMs"] = requested_after_observed_at_ms
        return {
            "sourceInstanceId": source_instance_id,
            "heartbeatSequence": heartbeat_sequence,
            "requestedAfterFrontendUptimeMs": round(
                requested_after_observed_at_ms,
                3,
            ),
            # Match the precision exposed by the acknowledgement snapshot so
            # an ACK received a few microseconds later cannot appear older
            # merely because one side was rounded and the other was not.
            "requestedAtUptimeSeconds": round(requested_at, 3),
        }

    def get_hot_path_metrics(self, *, limit: int = 50, include_active: bool = False) -> dict[str, Any]:
        query_limit = max(1, min(500, int(limit)))
        summary, latest = self._latency_metrics_store.snapshot(limit=query_limit)
        items = [
            {
                "sessionId": metric.session_id,
                "totalMs": metric.total_ms,
                "segments": metric.segments,
                "createdAt": metric.created_at,
            }
            for metric in latest
        ]
        active_items: list[dict[str, Any]] = []
        if include_active:
            with self._hot_path_lock:
                emitted = set(self._hot_path_reports_emitted)
                for tracer in self._hot_path_tracers.values():
                    snapshot = tracer.snapshot()
                    snapshot["reportEmitted"] = tracer.session_id in emitted
                    snapshot["active"] = tracer.session_id not in emitted
                    active_items.append(snapshot)
            active_items = active_items[-query_limit:]
        return {
            "summary": summary,
            "items": items,
            "activeItems": active_items,
            "postProcessing": self.get_post_processing_diagnostics(limit=min(query_limit, 30)),
            "includeActive": bool(include_active),
            "limit": query_limit,
        }

    @staticmethod
    def _post_processing_error_summary(exc: Exception) -> str:
        if isinstance(exc, ProviderTransportError):
            return str(exc)[:240]
        return f"{exc.__class__.__name__} during live mic post-processing"

    def _record_post_processing_diagnostic(self, entry: dict[str, Any]) -> None:
        if not _wa().Config.DIAGNOSTIC_LOGGING_ENABLED:
            return
        allowed = {
            "apiVersion",
            "createdAt",
            "deadlineMs",
            "durationMs",
            "engine",
            "error",
            "errorType",
            "fallbackToRaw",
            "fallbackPolicy",
            "fallbackModel",
            "fallbackReason",
            "fallbackUsed",
            "maxOutputTokens",
            "model",
            "openRouterReasoningEffort",
            "openRouterSemanticAttemptLimit",
            "outputChanged",
            "postProcessed",
            "configuredFallbackModel",
            "primaryBypassed",
            "primaryBypassReason",
            "primaryCircuitCooldownMs",
            "primaryFailureCode",
            "primaryFailureStatus",
            "primaryModel",
            "promptChars",
            "processedChars",
            "provider",
            "providerResponseChars",
            "rawChars",
            "rawWords",
            "reasonCodes",
            "runtimeBackend",
            "sessionIdPrefix",
            "status",
            "transcriptId",
            "usedModel",
        }
        sanitized = {key: copy.deepcopy(value) for key, value in entry.items() if key in allowed}
        sanitized.setdefault("apiVersion", _wa()._API_VERSION)
        sanitized.setdefault(
            "createdAt",
            _wa().datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        )
        with self._post_processing_diagnostics_lock:
            self._post_processing_diagnostics.appendleft(sanitized)

    def get_post_processing_diagnostics(self, *, limit: int = 20) -> dict[str, Any]:
        query_limit = max(1, min(30, int(limit)))
        with self._post_processing_diagnostics_lock:
            items = [copy.deepcopy(item) for item in list(self._post_processing_diagnostics)[:query_limit]]
            total_count = len(self._post_processing_diagnostics)
        return {
            "apiVersion": _wa()._API_VERSION,
            "items": items,
            "latest": items[0] if items else None,
            "count": total_count,
            "limit": query_limit,
        }
