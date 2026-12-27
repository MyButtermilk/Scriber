"""Controller shutdown drain, teardown, and persistence store closure."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from typing import Any

from src.runtime.cancellation import await_with_delayed_cancellation


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiShutdownMixin:
    """Controller shutdown drain, teardown, and persistence store closure."""

    _live_mic_start_close_task: asyncio.Task[int] | None = None

    def begin_shutdown(self) -> None:
        """Close admission to new work before the asynchronous drain."""
        self._shutting_down = True
        wake = getattr(self, "_meeting_detection_wake", None)
        if wake is not None:
            wake.set()
        self._cancel_pending_live_mic_start()
        self._cancel_live_mic_start_transition()
        self._retry_scheduler.cancel(cancel_running=True)

    def _close_audio_after_live_mic_start(self, timeout_seconds: float) -> asyncio.Task[int]:
        """Seal immediately and retain one close across timed-out or cancelled drains."""
        owner = _wa()._audio_admission_owner(self)
        owner.seal()

        async def close_after_start() -> int:
            # Startup rolls back its claim under this lock. Entering loss
            # first would block that release while the loss handler itself
            # waits for the lock. Cross the transition without holding the
            # lock during close, including any retry of an unconfirmed stop.
            async with _wa()._audio_admission_lock(self):
                pass
            return await owner.close(task_drain_timeout_seconds=timeout_seconds)

        def observe(task: asyncio.Task[int]) -> None:
            if not task.cancelled() and (error := task.exception()) is not None:
                _wa().logger.warning("Deferred native-audio close failed: {}", type(error).__name__)

        task = self._loop.create_task(close_after_start(), name="live_mic_start_shutdown")
        task.add_done_callback(observe)
        self._live_mic_start_close_task = task
        return task

    async def drain_background_tasks_for_shutdown(
        self,
        *,
        timeout_seconds: float = 5.0,
    ) -> int:
        """Cancel controller-owned work and wait briefly for resource cleanup."""
        self.begin_shutdown()
        # A stop-request waiter may still be queued, or its finalizer may be
        # waiting for startup to release the capture lock. Admit the shutdown
        # stop before sealing, then every accepted finalizer is in the join
        # below and no later stop can enter after the polisher snapshot.
        if (
            self._is_listening
            or self._live_mic_start_in_progress_generation is not None
            or self._pending_live_mic_native_cleanup is not None
        ):
            self._admit_live_mic_finalizer()
        self._live_mic_finalizer_supervisor.seal()
        audio_timeout = max(0.0, min(2.0, float(timeout_seconds)))
        startup_close = self._live_mic_start_close_task
        if startup_close is not None and startup_close.done():
            # A later drain can retry a failed close on the retained claim.
            self._live_mic_start_close_task = startup_close = None
        if startup_close is None and self._live_mic_start_in_progress_generation is not None:
            startup_close = self._close_audio_after_live_mic_start(audio_timeout)
        replay_execution, self._provider_replay_execution = (
            self._provider_replay_execution,
            None,
        )
        if replay_execution is not None:
            replay_execution.fail("shutdown")
            self._spawn_detached(
                replay_execution.close(),
                name="provider_replay_shutdown_cleanup",
            )
        current = asyncio.current_task()
        maintenance_task = self._meeting_retention_task
        start_task = getattr(self, "_live_mic_start_task", None)
        tasks = {
            task
            for task in (
                *self._running_tasks.values(),
                *self._summary_tasks.values(),
                *self._meeting_tasks.values(),
                *self._meeting_import_tasks.values(),
                *getattr(self, "_meeting_import_upload_tasks", {}).values(),
                *self._meeting_capture_watchdogs.values(),
                *self._local_polishing_watch_tasks.values(),
                *self._local_polishing_prewarm_tasks.values(),
                self._device_change_task,
                self._meeting_detection_task,
                self._meeting_retention_task,
                start_task,
            )
            if task is not None
            if task is not current and not task.done()
        }
        for task in tasks:
            if task is not start_task or not task.cancelling():
                task.cancel()

        async def close_polisher_after_live_finalizers() -> None:
            finalizers = tuple(task for task in self._live_mic_finalizer_tasks if task is not current)
            if finalizers:
                await asyncio.gather(*(asyncio.shield(task) for task in finalizers), return_exceptions=True)
            await self._local_polisher.close()

        local_polishing_close_task = self._local_polishing_close_task
        if local_polishing_close_task is None:
            local_polishing_close_task = self._loop.create_task(
                close_polisher_after_live_finalizers(),
                name="local_polishing_shutdown",
            )
            self._local_polishing_close_task = local_polishing_close_task

        # Live Mic finalization is cleanup, not cancellable background work.
        # Observe it within the same bounded drain window. In particular, an
        # already-running stop owns provider finalization and the transcript
        # commit after it has lowered ``_is_listening``; a second shutdown stop
        # is therefore an idempotent no-op and cannot replace this join.
        wait_tasks = set(tasks)
        if startup_close is not None:
            wait_tasks.add(startup_close)
        if local_polishing_close_task is not current:
            wait_tasks.add(local_polishing_close_task)
        background_stop_task = getattr(self, "_background_stop_task", None)
        if background_stop_task is not None and background_stop_task is not current and not background_stop_task.done():
            wait_tasks.add(background_stop_task)
        wait_tasks.update(task for task in self._live_mic_finalizer_tasks if task is not current and not task.done())
        pending: set[asyncio.Task] = set()
        try:
            if wait_tasks:
                done, pending = await asyncio.wait(
                    wait_tasks,
                    timeout=max(0.0, float(timeout_seconds)),
                )
                if done:
                    await asyncio.gather(*done, return_exceptions=True)
                if pending:
                    _wa().logger.warning(
                        "Timed out waiting for {} background task(s) during shutdown",
                        len(pending),
                    )
        finally:
            # Cancelling a maintenance coroutine cannot stop its SQLite thread.
            # Its barriers retain that worker, and this join must outlive the
            # generic drain timeout before callers may close persistence stores.
            if maintenance_task is not None and maintenance_task is not current:
                _, maintenance_join_cancel = await await_with_delayed_cancellation(
                    asyncio.gather(maintenance_task, return_exceptions=True)
                )
                pending.discard(maintenance_task)
                if maintenance_join_cancel is not None:
                    raise maintenance_join_cancel

        # Finalizers outlive a timed-out caller drain. Retain and observe them
        # without the cancellation used for generic background work below.
        await self._live_mic_finalizer_supervisor.close(timeout_seconds=0.0)

        settings_task = self._settings_persist_task
        if settings_task is not None and not settings_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(settings_task),
                    timeout=max(0.0, min(2.0, float(timeout_seconds))),
                )
            except TimeoutError:
                _wa().logger.warning("Timed out waiting for settings persistence during shutdown")
            except Exception as exc:
                _wa().logger.warning(f"Settings persistence failed during shutdown: {exc}")
        metric_pending = await self._wait_for_pending_metric_writes(max(0.0, min(2.0, float(timeout_seconds))))
        if metric_pending:
            _wa().logger.warning(
                "Timed out waiting for {} metric write(s) during shutdown",
                metric_pending,
            )
        detached_pending = await self._detached_task_supervisor.close(
            timeout_seconds=max(0.0, min(2.0, float(timeout_seconds))),
        )
        if detached_pending:
            _wa().logger.warning(
                "Timed out waiting for {} detached task(s) during shutdown",
                detached_pending,
            )
            # Long enough for the last deletion of a recording at its provider.
            still_pending = await self._detached_task_supervisor.drain(
                timeout_seconds=max(0.0, min(1.25, float(timeout_seconds))),
                cancel=True,
            )
            if still_pending:
                _wa().logger.warning(
                    "Controller shutdown left {} cancelled detached task(s) pending",
                    still_pending,
                )
        analyzer_cleanup_pending = 0
        if _wa().ScriberPipeline is not None:
            try:
                from src.pipeline import _AnalyzerCache

                analyzer_cleanup_pending = await _AnalyzerCache.drain_pending_cleanup_tasks(
                    timeout_seconds=max(0.0, min(2.0, float(timeout_seconds)))
                )
            except Exception as exc:
                _wa().logger.warning(
                    "Analyzer cleanup drain failed during shutdown: {}",
                    type(exc).__name__,
                )
        if analyzer_cleanup_pending:
            _wa().logger.warning(
                "Timed out waiting for {} analyzer cleanup task(s) during shutdown",
                analyzer_cleanup_pending,
            )
            # Live dictations delete their recording at the provider here too.
            still_pending = await _AnalyzerCache.drain_pending_cleanup_tasks(
                timeout_seconds=max(0.0, min(1.25, float(timeout_seconds))),
                cancel=True,
            )
            if still_pending:
                _wa().logger.warning(
                    "Controller shutdown left {} cancelled analyzer cleanup task(s) pending",
                    still_pending,
                )
        audio_admission_pending = 0
        audio_admission_error: Exception | None = None
        try:
            # Native producer stop belongs to admission loss handler. Run it
            # before generic reader drains so no producer can write into a
            # recorder that shutdown already joined.
            if startup_close is None:
                audio_admission_pending = (
                    await _wa()._audio_admission_owner(self).close(task_drain_timeout_seconds=audio_timeout)
                )
            elif startup_close.done():
                audio_admission_pending = startup_close.result()
            # Otherwise the bounded wait above already counted this close.
        except Exception as exc:
            audio_admission_error = exc
            _wa().logger.warning(
                "Native-audio admission shutdown warning: {}",
                type(exc).__name__,
            )
        if audio_admission_pending:
            _wa().logger.warning(
                "Timed out waiting for {} native-audio heartbeat task(s) during shutdown",
                audio_admission_pending,
            )

        retained_ownerships = tuple(_wa()._meeting_capture_ownership_registry(self).values())
        protected_recorders = {
            id(ownership.recorder)
            for ownership in retained_ownerships
            if ownership.native_capture_started and ownership.recorder is not None
        }
        recorders = [
            recorder for recorder in self._meeting_recorders.values() if id(recorder) not in protected_recorders
        ]
        self._meeting_recorders = {
            meeting_id: recorder
            for meeting_id, recorder in self._meeting_recorders.items()
            if id(recorder) in protected_recorders
        }
        if recorders:
            await asyncio.gather(
                *(asyncio.to_thread(recorder.stop, min(2.0, timeout_seconds)) for recorder in recorders),
                return_exceptions=True,
            )
        protected_live = {
            id(ownership.live_transcriber)
            for ownership in retained_ownerships
            if ownership.native_capture_started and ownership.live_transcriber is not None
        }
        live_transcribers = [
            transcriber
            for transcriber in self._meeting_live_transcribers.values()
            if id(transcriber) not in protected_live
        ]
        self._meeting_live_transcribers = {
            meeting_id: transcriber
            for meeting_id, transcriber in self._meeting_live_transcribers.items()
            if id(transcriber) in protected_live
        }
        if live_transcribers:
            await asyncio.gather(
                *(transcriber.stop() for transcriber in live_transcribers),
                return_exceptions=True,
            )
        provider_http_transport_pending = 0
        try:
            provider_http_transport_closed = await self._provider_http_transport.close()
            if not provider_http_transport_closed:
                provider_http_transport_pending = 1
                _wa().logger.warning(
                    "Provider HTTP transport close deferred to {} active workflow(s)",
                    self._provider_http_transport.diagnostics()["activeBorrowCount"],
                )
        except Exception as exc:
            _wa().logger.warning(
                "Provider HTTP transport shutdown warning: {}",
                type(exc).__name__,
            )
        summarization_providers = sys.modules.get("src.summarization_providers")
        close_openai_http = getattr(summarization_providers, "close_shared_openai_http_client", None)
        if callable(close_openai_http):
            try:
                await close_openai_http()
            except Exception as exc:
                _wa().logger.warning(
                    "OpenAI HTTP client shutdown warning: {}",
                    type(exc).__name__,
                )
        if audio_admission_error is not None:
            raise RuntimeError("Graceful shutdown could not confirm native-audio cleanup") from audio_admission_error
        return (
            len(pending)
            + metric_pending
            + detached_pending
            + analyzer_cleanup_pending
            + audio_admission_pending
            + provider_http_transport_pending
        )

    def shutdown(self) -> None:
        self.begin_shutdown()
        replay_execution, self._provider_replay_execution = (
            self._provider_replay_execution,
            None,
        )
        if replay_execution is not None:
            replay_execution.fail("shutdown")
            if not self._loop.is_closed():
                self._spawn_detached_threadsafe(
                    replay_execution.close,
                    name="provider_replay_shutdown_cleanup",
                )
        self._detached_task_supervisor.seal()
        self._live_mic_finalizer_supervisor.seal()
        for task in (
            *self._running_tasks.values(),
            *self._summary_tasks.values(),
            *self._meeting_tasks.values(),
            *self._meeting_import_tasks.values(),
            *getattr(self, "_meeting_import_upload_tasks", {}).values(),
        ):
            if not task.done():
                task.cancel()
        for task in self._meeting_capture_watchdogs.values():
            if not task.done():
                task.cancel()
        self._meeting_capture_watchdogs.clear()
        for task in self._local_polishing_watch_tasks.values():
            if not task.done():
                task.cancel()
        self._local_polishing_watch_tasks.clear()
        for task in self._local_polishing_prewarm_tasks.values():
            if not task.done():
                task.cancel()
        self._local_polishing_prewarm_tasks.clear()
        self._local_polishing_prewarm_target = None
        self._pending_audio_payload = None
        if self._audio_broadcast_task is not None:
            self._audio_broadcast_task.cancel()
            self._audio_broadcast_task = None
        self._pending_transcript_partial = None
        self._pending_transcript_finals.clear()
        if self._transcript_broadcast_task is not None:
            self._transcript_broadcast_task.cancel()
            self._transcript_broadcast_task = None
        self._pending_control_payloads.clear()
        self._meeting_levels = _wa().MeetingLevels({})
        if self._control_broadcast_task is not None:
            self._control_broadcast_task.cancel()
            self._control_broadcast_task = None
        self._pending_device_change = None
        if self._device_change_task is not None:
            self._device_change_task.cancel()
            self._device_change_task = None
        if self._meeting_detection_task is not None:
            self._meeting_detection_task.cancel()
            self._meeting_detection_task = None
        if self._meeting_retention_task is not None:
            self._meeting_retention_task.cancel()
            if self._meeting_retention_task.done():
                self._meeting_retention_task = None
        # Cancel pending debounce timers so they don't fire on a tearing-down loop.
        self._cancel_settings_persist_timer()
        if self._history_broadcast_handle is not None:
            self._history_broadcast_handle.cancel()
            self._history_broadcast_handle = None

        if self._ptt_task:
            self._ptt_task.cancel()
            self._ptt_task = None
        if self._toggle_hotkey_poll_task:
            self._toggle_hotkey_poll_task.cancel()
            self._toggle_hotkey_poll_task = None
        if self._mic_watchdog_task:
            self._mic_watchdog_task.cancel()
            self._mic_watchdog_task = None
        self._cancel_post_recording_mic_prewarm_timer()
        if self._mic_post_recording_prewarm_stop_task:
            self._mic_post_recording_prewarm_stop_task.cancel()
            self._mic_post_recording_prewarm_stop_task = None
        if self._background_stop_task:
            self._background_stop_task.cancel()
            self._background_stop_task = None
        for task in list(self._overlay_tasks):
            task.cancel()
        self._overlay_tasks.clear()
        recorders, self._meeting_recorders = list(self._meeting_recorders.values()), {}
        for recorder in recorders:
            try:
                recorder.stop(timeout=1.0)
            except Exception as exc:
                _wa().logger.warning(
                    "Meeting recorder cleanup warning: {}",
                    type(exc).__name__,
                )

        kb = self._keyboard
        if kb and hasattr(kb, "clear_all_hotkeys"):
            try:
                kb.clear_all_hotkeys()
            except Exception as exc:
                _wa().logger.debug(f"Hotkey cleanup warning: {exc}")

        if self._mic_prewarm_task:
            self._mic_prewarm_task.cancel()
            self._mic_prewarm_task = None
        try:
            self._mic_prewarm.stop()
        except Exception as exc:
            _wa().logger.debug(f"Mic prewarm cleanup warning: {exc}")

        try:
            self._device_monitor.stop()
        except Exception as exc:
            _wa().logger.debug(f"[DeviceMonitor] stop warning: {exc}")

        try:
            self._flush_settings_persist_sync()
        except Exception as exc:
            _wa().logger.warning(f"Settings persist flush during shutdown failed: {exc}")

    def close_persistence_stores(self) -> None:
        """Close controller-owned and shared SQLite connections after draining work."""
        stores: list[tuple[str, Callable[[], None]]] = [
            ("job store", self._job_store.close),
            ("latency metrics store", self._latency_metrics_store.close),
            ("transcript database", _wa().db._close_all_connections),
        ]
        admission_store = getattr(self, "_audio_admission_store", None)
        if admission_store is not None and callable(getattr(admission_store, "close", None)):
            stores.insert(0, ("audio admission store", admission_store.close))
        artifact_store = getattr(self, "_transcript_artifacts", None)
        if artifact_store is not None:
            stores.insert(2, ("transcript artifact store", artifact_store.close))
        import_store = getattr(self, "_meeting_import_store", None)
        if import_store is not None:
            stores.insert(2, ("meeting import store", import_store.close))
        for name, close_store in stores:
            try:
                close_store()
            except Exception as exc:
                _wa().logger.warning("Failed to close {} connections: {}", name, exc)
