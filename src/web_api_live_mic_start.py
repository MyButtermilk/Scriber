"""Live microphone session startup, native cleanup retries, and emergency pipeline stop."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import sys
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import cached_property
from typing import Any
from uuid import uuid4

from src.api.live_mic_routes import LiveMicStartCommand, PushToTalkCommand
from src.core.error_diagnostics import exception_diagnostics
from src.core.error_taxonomy import microphone_start_error_code
from src.core.provider_audio_formats import (
    SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
    AudioInputFormat,
    speechmatics_batch_endpoint_is_custom,
)
from src.core.provider_errors import ProviderUserError, SpeechmaticsLanguageRequired
from src.core.speechmatics_language import speechmatics_language
from src.core.state_machine import RecordingState
from src.core.ws_contracts import session_started_event
from src.data.audio_admission_store import AudioAdmissionClaim, AudioAdmissionConflict
from src.live_mic_capture import cold_microphone_input
from src.mic_prewarm import RustAudioPrewarmManager
from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.dictation_target import DictationInsertion, DictationTarget
from src.runtime.env_values import env_int
from src.runtime.provider_replay import (
    PROVIDER_REPLAY_AZURE_REGION,
    ProviderReplayConflict,
    ProviderReplayError,
    ProviderReplayExecution,
)
from src.runtime.update_admission import update_admission_for
from src.transcript_artifacts import freeze_provider_route
from src.web_api_models import TranscriptRecord, _LiveMicStartAborted


def _wa() -> Any:
    return sys.modules["src.web_api"]


async def _load_cold_live_mic_runtime() -> Any:
    # Native Stop uses the default executor. Keep its last worker available
    # even when Pipecat import is blocked, and join the import on rollback.
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="live-mic-import")
    try:
        return await asyncio.get_running_loop().run_in_executor(
            pool, copy_context().run, _wa()._load_scriber_pipeline_runtime
        )
    finally:
        pool.shutdown(wait=False)


class _WebApiLiveMicStartMixin:
    """Live microphone session startup, native cleanup retries, and emergency pipeline stop."""

    _mic_prewarm: RustAudioPrewarmManager

    @cached_property
    def _live_mic_handoff_lock(self) -> asyncio.Lock:
        """Order Live Mic starts against the previous capture's durable release."""
        return asyncio.Lock()

    async def start_listening(
        self,
        *,
        post_process: bool = False,
        tauri_hotkey_marker: dict[str, Any] | None = None,
        provider_replay_execution: ProviderReplayExecution | None = None,
        push_to_talk: PushToTalkCommand | None = None,
        queued_command: LiveMicStartCommand | None = None,
        dictation_target: DictationTarget | None = None,
    ) -> ProviderUserError | None:
        controller_entry_ns = _wa().time.perf_counter_ns()
        # A start waiting behind another claimant has no generation yet.
        # A Stop accepted while it waits also revokes that earlier intent.
        stop_epoch = self._live_mic_stop_epoch
        # Native Python hotkeys and queued continuations may bypass HTTP.
        # Count them even while they wait for the capture lock.
        async with (
            update_admission_for(self).activity() as admitted,
            self._live_mic_handoff_lock,
            _wa()._audio_admission_lock(self),
        ):
            if not admitted or self._shutting_down or stop_epoch != self._live_mic_stop_epoch:
                return None
            if queued_command is not None:
                # Stop may revoke a continuation while it waits for this lock.
                # Consume only its exact command once admission is serialized.
                if self._pending_live_mic_start is not queued_command:
                    return None
                self._cancel_pending_live_mic_start()
            if push_to_talk is not None and self._push_to_talk_owner != push_to_talk:
                return None
            if push_to_talk is None and not self._is_listening:
                self._push_to_talk_owner = None
            if self._is_stopping or (self._background_stop_task is not None and not self._background_stop_task.done()):
                if provider_replay_execution is not None:
                    # Replay activation must retain its exact execution binding;
                    # the ordinary continuation queue cannot carry that binding.
                    raise ProviderReplayConflict(
                        "provider replay cannot activate while live microphone stop is pending"
                    )
                self._queue_live_mic_start(
                    post_process=post_process,
                    tauri_hotkey_marker=tauri_hotkey_marker,
                    push_to_talk=push_to_talk,
                    dictation_target=dictation_target,
                )
                return None
            if self._is_listening:
                return None

            if (
                post_process
                and _wa().Config.POST_PROCESSING_ENABLED
                and str(_wa().Config.POST_PROCESSING_ENGINE).strip().lower() == "local"
            ):
                # Model startup overlaps provider/audio preparation so the
                # post-processing hotkey never adds avoidable latency after
                # dictation has already completed.
                self._schedule_local_polishing_prewarm(_wa().Config.LOCAL_POLISHING_VARIANT)

            # Trace from controller entry. The previous tracer was created only
            # after provider validation, admission, overlay scheduling, and
            # pipeline construction, so production logs hid a meaningful part
            # of the user-visible Preparing interval.
            session_id = uuid4().hex
            self._start_hot_path_tracer(
                session_id,
                tauri_hotkey_marker=tauri_hotkey_marker,
                start_request_timestamp_ns=controller_entry_ns,
            )
            self._mark_hot_path(session_id, "controller_accepted")

            # Publish the start generation before the first await.  Both the
            # durable Meeting-owner lookup and the cross-process audio lease
            # lookup can block in SQLite; an explicit Stop arriving in either
            # window must cancel this exact start instead of reporting that
            # Live Mic is already stopped while startup continues.
            start_generation = self._begin_live_mic_start_transition()
            try:
                info = await _wa()._live_mic_audio_conflict(self)
            except BaseException:
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                raise
            if self._live_mic_start_transition_cancelled(start_generation):
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                return None
            if info is not None:
                self._emit_workflow_event(
                    message="Live mic session rejected by native audio admission",
                    event="api.session.start_rejected",
                    workflow="live_mic",
                    stage="audio_admission",
                    level="WARNING",
                    session_id=session_id,
                    milestone=True,
                    outcome="rejected",
                    error_category=info.category.value,
                    meta={"provider_error_code": info.code},
                )
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                await self.broadcast(self._provider_error_event_from_info(info))
                return info

            if provider_replay_execution is not None:
                if tauri_hotkey_marker is None or bool(post_process) is not bool(
                    provider_replay_execution.post_processing_enabled
                ):
                    self._finish_live_mic_start_transition(start_generation)
                    self._clear_hot_path_tracer(session_id)
                    raise ProviderReplayConflict("provider replay activation mode is not bound")
                if self._provider_replay_execution is not None:
                    self._finish_live_mic_start_transition(start_generation)
                    self._clear_hot_path_tracer(session_id)
                    raise ProviderReplayConflict("another provider replay is active")

            predecessor = next(reversed(self._live_mic_insertion_done.values()), None)
            defer_injection = predecessor is not None and not predecessor.done()

            live_provider: str | None = None
            live_language = _wa().Config.LANGUAGE or "auto"
            live_execution_route = None
            try:
                if provider_replay_execution is not None:
                    live_provider = {
                        "microsoft": "azure_mai",
                        "soniox": "soniox",
                        "speechmatics": "speechmatics_async",
                    }.get(provider_replay_execution.provider)
                    if live_provider is None:
                        raise ProviderReplayConflict("provider replay provider is invalid")
                else:
                    live_provider = self._select_available_provider()
                    self._validate_live_provider_ready(live_provider)
                    if live_provider == "speechmatics":
                        # Agent STT requires a fixed language. Reject before
                        # prewarm/capture and bind the same choice across startup.
                        route = freeze_provider_route(
                            workload="live_mic",
                            provider=live_provider,
                            language=live_language,
                            diarization_requested=False,
                        )
                        if route.language == "auto":
                            raise SpeechmaticsLanguageRequired()
                        live_language = route.language
                        live_execution_route = route.execution_route()
                    elif live_provider == "speechmatics_async":
                        live_language = speechmatics_language(live_language)
            except Exception as exc:
                provider_used = live_provider or self._active_provider or _wa().Config.DEFAULT_STT_SERVICE
                info = self._provider_user_error(exc, provider=provider_used)
                self._set_status("Error")
                self._emit_workflow_event(
                    message=f"Live mic session rejected before start: {info.message}",
                    event="api.session.start_rejected",
                    workflow="live_mic",
                    stage="session_start",
                    level="ERROR",
                    provider=provider_used,
                    milestone=True,
                    outcome="failure",
                    error_category=info.category.value,
                    meta={
                        "error_type": type(exc).__name__,
                        "provider_error_code": info.code,
                    },
                )
                await self.broadcast(self._provider_error_event_from_info(info))
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                return info

            self._mark_hot_path(session_id, "start_preflight_done")

            started_at = _wa().datetime.now()
            rec = TranscriptRecord(
                id=session_id,
                title=f"Live Mic {started_at.strftime('%Y-%m-%d %H:%M')}",
                date=_wa()._format_date_label(started_at),
                duration="00:00",
                status="recording",
                type="mic",
                language=live_language,
            )
            rec.start()

            # Show initializing overlay immediately for user feedback without
            # blocking microphone startup on shell IPC or WebView wakeup.
            self._overlay_audio_enabled = False
            self._show_initializing_overlay_async(session_id=session_id)
            # Let the scheduled overlay task submit shell IPC before synchronous
            # provider/pipeline setup resumes on this event-loop turn.
            await asyncio.sleep(0)
            if self._live_mic_start_transition_cancelled(start_generation):
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                return None

            # Callback to transition overlay when mic is ready
            def on_mic_ready():
                if session_id != self._session_id:
                    return
                if self._is_stopping:
                    _wa().logger.debug("Ignoring on_mic_ready because stop is already in progress")
                    return
                if self._pipeline is None or self._recording_state_machine.state is not RecordingState.INITIALIZING:
                    _wa().logger.debug("Ignoring stale on_mic_ready callback for inactive session")
                    return
                _wa().logger.debug("on_mic_ready callback triggered - transitioning overlay to recording mode")
                self._mark_hot_path(session_id, "mic_ready")
                self._set_recording_state(RecordingState.RECORDING, context="on_mic_ready")
                self._set_status("Listening", session_id=session_id)
                self._overlay_audio_enabled = True
                self._show_recording_overlay_async(session_id=session_id)
                # This is the narrowest currently acknowledged visibility
                # boundary: recording state has transitioned and both status
                # and overlay updates have been queued for their owners.
                self._mark_hot_path(session_id, "recording_state_visible")
                if provider_replay_execution is not None:
                    with contextlib.suppress(ProviderReplayError):
                        provider_replay_execution.marker("recording_state_visible")
                _wa().logger.info("Microphone ready - recording started")
                self._emit_workflow_event(
                    message="Microphone ready - recording started",
                    event="pipeline.mic.ready",
                    workflow="live_mic",
                    stage="mic_ready",
                    component="pipeline",
                    session_id=session_id,
                    record=rec,
                    provider=self._active_provider,
                    milestone=True,
                    outcome="success",
                )

            # Callback for pipeline errors (e.g., Soniox websocket timeout)
            def on_pipeline_error(error_msg: str):
                if session_id != self._session_id:
                    return
                diagnostics = exception_diagnostics(error_msg)
                try:
                    diagnostics_getter = getattr(self._pipeline, "last_error_diagnostics", None)
                    if callable(diagnostics_getter):
                        pipeline_diagnostics = diagnostics_getter()
                        if isinstance(pipeline_diagnostics, dict):
                            diagnostics.update(pipeline_diagnostics)
                except Exception as diagnostics_exc:
                    _wa().logger.warning(
                        "Pipeline failure diagnostics unavailable (error_type={})", type(diagnostics_exc).__name__
                    )
                _wa().logger.error("Pipeline error callback received")
                if provider_replay_execution is not None:
                    provider_replay_execution.fail("provider_failed")
                provider_used = self._active_provider
                self._record_live_mic_provider_failure(session_id, provider_used or "", error_msg)
                self._set_recording_state(RecordingState.FAILED, context="pipeline_error")
                self._set_status("Error")
                self._overlay_audio_enabled = False

                info = self._provider_user_error(error_msg, provider=provider_used)
                category = info.category
                user_msg = info.message
                self._notify_live_mic_failure_async(
                    session_id=session_id,
                    error_category=category.value,
                )
                error_payload = self._provider_error_event(error_msg, provider=provider_used, session_id=session_id)
                _wa().logger.warning(
                    "Pipeline error callback classified (category={}, code={})",
                    category.value,
                    info.code or "unknown",
                )
                self._emit_workflow_event(
                    message=f"Pipeline error: {user_msg}",
                    event="pipeline.audio.failed" if info.provider == "microphone" else "pipeline.provider.failed",
                    workflow="live_mic",
                    stage="audio_start" if info.provider == "microphone" else "pipeline_error",
                    level="ERROR",
                    component="microphone" if info.provider == "microphone" else "pipeline",
                    session_id=session_id,
                    record=rec,
                    provider=self._active_provider,
                    milestone=True,
                    outcome="failure",
                    error_category=category.value,
                    meta={
                        **diagnostics,
                        "provider_error_code": info.code,
                    },
                )

                # Broadcast error to frontend and stop the pipeline
                def schedule_cleanup():
                    self._spawn_detached(
                        self.broadcast(error_payload),
                        name="provider_error_broadcast",
                    )
                    # Schedule pipeline stop to clean up properly
                    self._spawn_detached(
                        self._emergency_stop_pipeline(session_id=session_id, failure_message=user_msg),
                        name="provider_error_emergency_stop",
                    )

                self._loop.call_soon_threadsafe(schedule_cleanup)

            def on_text_injected(_text: str):
                if session_id != self._session_id:
                    return
                if provider_replay_execution is not None:
                    provider_replay_execution.marker("injection_callback_completed")
                self._mark_hot_path(session_id, "first_paste")
                self._emit_hot_path_report_once(session_id)
                self._emit_workflow_event(
                    message="Text injected",
                    event="injector.paste.succeeded",
                    workflow="live_mic",
                    stage="inject_done",
                    component="injector",
                    session_id=session_id,
                    record=rec,
                    provider=self._active_provider,
                    milestone=True,
                    outcome="success",
                    meta={"chars": len(_text or "")},
                )

            def on_injection_marker(marker: str, timestamp_ns: int | None = None):
                if session_id != self._session_id:
                    return
                if marker in {
                    "injection_target_validated",
                    "clipboard_set",
                    "paste_requested",
                    "paste",
                }:
                    self._mark_hot_path(session_id, marker, timestamp_ns=timestamp_ns)
                    if provider_replay_execution is not None and marker in {
                        "clipboard_set",
                        "paste",
                    }:
                        provider_replay_execution.marker(marker)
                elif provider_replay_execution is not None and marker == "target_changed_after_paste":
                    provider_replay_execution.fail("target_mismatch")

            def mark_session(marker: str, timestamp_ns: int | None = None) -> None:
                self._mark_hot_path(session_id, marker, timestamp_ns=timestamp_ns)

            def on_last_audio_chunk_sent():
                timestamp_ns = _wa().time.perf_counter_ns()
                mark_session("last_chunk_sent_to_pipeline", timestamp_ns)
                mark_session("last_chunk_sent", timestamp_ns)

            def schedule_provider_replay_stop(
                delay_seconds: float,
                *,
                replace_existing: bool = False,
                failure_code: str | None = None,
            ) -> None:
                if provider_replay_execution is None:
                    return

                def schedule_replay_stop() -> None:
                    if self._provider_replay_execution is not provider_replay_execution:
                        return
                    existing = provider_replay_execution.auto_stop_task
                    if existing is not None and not existing.done():
                        if not replace_existing:
                            return
                        existing.cancel()

                    async def stop_after_fixture_audio() -> None:
                        if delay_seconds > 0:
                            await asyncio.sleep(delay_seconds)
                        if (
                            self._provider_replay_execution is provider_replay_execution
                            and self._is_listening
                            and self._session_id == session_id
                        ):
                            if failure_code:
                                provider_replay_execution.fail(failure_code)
                            await self.stop_listening()

                    provider_replay_execution.auto_stop_task = self._loop.create_task(
                        stop_after_fixture_audio(),
                        name="provider_replay_auto_stop",
                    )

                self._loop.call_soon_threadsafe(schedule_replay_stop)

            def on_provider_replay_fixture_consumed() -> None:
                # The frame reader fires this after consuming the block that
                # contains the fixture's final byte. The benchmark-only manual
                # mode holds the real session open for one visible frontend
                # Stop interaction; its existing timeout remains the
                # fail-closed cleanup owner.
                if provider_replay_execution is not None and provider_replay_execution.manual_stop_required:
                    try:
                        provider_replay_execution.mark_manual_stop_ready()
                    except ProviderReplayError:
                        provider_replay_execution.fail("manual_stop_missing")
                        schedule_provider_replay_stop(0.0, replace_existing=True)
                    return
                # Normal and non-manual replay behavior remains immediate.
                schedule_provider_replay_stop(0.0, replace_existing=True)

            def on_audio_level(rms: float):
                if self._live_mic_start_in_progress_generation == start_generation:
                    # The cold capture precedes publication of _session_id.
                    # Trace it without updating another session's UI or warnings.
                    if not self._live_mic_start_transition_cancelled(start_generation):
                        mark_session("first_audio_frame")
                        if rms >= self._mic_low_rms_clear_threshold:
                            mark_session("first_audible_audio_frame")
                    return
                self._on_audio_level(rms, session_id=session_id)
                if provider_replay_execution is None or max(0.0, float(rms)) < self._mic_low_rms_clear_threshold:
                    return
                # The exact replay source is paced by the Windows audio worker,
                # so wall-clock fixture duration is not an authoritative end
                # boundary: scheduler oversleep can leave valid fixture blocks
                # unwritten. The reader's final-byte callback above owns the
                # normal stop. This delayed task is only a fail-closed watchdog
                # for a missing callback and must never produce measured data.
                duration_seconds = provider_replay_execution.authoritative_fixture_duration_ms / 1000.0
                schedule_provider_replay_stop(
                    duration_seconds + max(5.0, min(30.0, duration_seconds * 0.25)),
                    failure_code="capture_timeout",
                )

            def check_start_current(stage: str) -> None:
                if self._live_mic_start_transition_cancelled(start_generation):
                    raise _LiveMicStartAborted(f"Live microphone start was cancelled {stage}")

            self._active_provider = live_provider
            self._cancel_post_recording_mic_prewarm_timer()
            pipeline_runtime_was_cold = _wa().ScriberPipeline is None
            prewarm_start_pending = getattr(self._mic_prewarm, "start_pending", False) is True
            mic_prewarm_manager = (
                self._mic_prewarm
                if _wa().Config.MIC_ALWAYS_ON or prewarm_start_pending or self._mic_prewarm.is_active
                else None
            )
            recheck_audio_conflict = False
            try:
                if mic_prewarm_manager is None and not pipeline_runtime_was_cold:
                    paused = await self._pause_idle_mic_prewarm_for_capture()
                    recheck_audio_conflict = paused is not False

                check_start_current("before audio admission")

                # Only a real prewarm shutdown creates an ownership-changing
                # wait that needs the legacy second read. Always-on adoption
                # and no-op idle pauses do not mutate ownership here, and the
                # persistent audio CAS below remains the final cross-process
                # admission authority.
                if recheck_audio_conflict:
                    conflict_fn = _wa()._live_mic_audio_conflict
                    default_conflict_fn = getattr(
                        sys.modules.get("src.web_api_meeting_helpers"),
                        "_live_mic_audio_conflict",
                        None,
                    )
                    if conflict_fn is default_conflict_fn:
                        info = await conflict_fn(self, include_foreign_claim=False)
                    else:
                        params = inspect.signature(conflict_fn).parameters
                        if "include_foreign_claim" in params or any(
                            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
                        ):
                            info = await conflict_fn(self, include_foreign_claim=False)
                        else:
                            info = await conflict_fn(self)
                else:
                    info = None
            except BaseException as admission_exc:
                self._active_provider = None
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
                self._resume_idle_mic_prewarm_after_capture()
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                if isinstance(admission_exc, _LiveMicStartAborted):
                    return None
                raise
            if info is not None:
                self._active_provider = None
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
                self._resume_idle_mic_prewarm_after_capture()
                self._finish_live_mic_start_transition(start_generation)
                await self.broadcast(self._provider_error_event_from_info(info))
                self._clear_hot_path_tracer(session_id)
                return info

            # Until publication only startup has the native producer. A loss
            # handler must not wait for the capture lock while startup holds it
            # and is waiting for that very loss to finish its durable release.
            startup_stopped: asyncio.Future[bool] = self._loop.create_future()
            capture_stopped = asyncio.Event()
            lost_during_start: asyncio.Future[None] = self._loop.create_future()

            async def on_capture_stopped() -> None:
                # After native EOS, a new start must wait for this receipt
                # before its caller can use the next pipeline.
                # Lease loss can still take the shared capture lock while
                # SQLite is busy. The gate never waits for provider text.
                async with self._live_mic_handoff_lock:
                    await self._on_live_mic_capture_stopped(
                        session_id=session_id, pipeline=pipeline, capture_stopped=capture_stopped
                    )

            async def settle_live_mic_after_loss(claim: AudioAdmissionClaim, _reason: str) -> None:
                if not startup_stopped.done() and not lost_during_start.done():
                    lost_during_start.set_result(None)
                    if self._live_mic_start_in_progress_generation == start_generation:
                        self._cancel_live_mic_start_transition()
                if await asyncio.shield(startup_stopped) or capture_stopped.is_set():
                    return
                # A published session or an unconfirmed rollback still needs
                # the regular, session-scoped native stop and retry path.
                stopped = await self._emergency_stop_pipeline(session_id=claim.owner_id, release_audio_claim=False)
                # The normal stop or the failed runner may have confirmed
                # this exact capture while emergency stop waited for the lock.
                if stopped is not True and not capture_stopped.is_set():
                    raise RuntimeError("Live Mic pipeline stop was not confirmed")

            try:
                await _wa()._claim_persistent_audio(
                    self, owner_kind="live_mic", owner_id=session_id, loss_handler=settle_live_mic_after_loss
                )
            except AudioAdmissionConflict as conflict:
                startup_stopped.set_result(True)
                self._active_provider = None
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
                self._resume_idle_mic_prewarm_after_capture()
                self._finish_live_mic_start_transition(start_generation)
                info = _wa()._live_mic_admission_conflict_info(self, conflict.active)
                await self.broadcast(self._provider_error_event_from_info(info))
                self._clear_hot_path_tracer(session_id)
                return info
            except BaseException:
                # A failed acquire can retain a claim for retry, but has not
                # handed us a producer yet.
                startup_stopped.set_result(True)
                self._active_provider = None
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
                self._resume_idle_mic_prewarm_after_capture()
                self._finish_live_mic_start_transition(start_generation)
                self._clear_hot_path_tracer(session_id)
                raise

            cold_start_prewarm_started = False
            cold_start_prebuffer_ms = 0
            early_microphone = None
            runtime_load: asyncio.Task[Any] | None = None
            try:
                self._mark_hot_path(session_id, "audio_claimed")
                # Stop can arrive while the lease is being committed. Roll it
                # back before starting a native prebuffer or loading Pipecat.
                check_start_current("during audio admission")
                # Establish native capture before submitting the expensive
                # Pipecat import. Using the same default executor concurrently
                # was not capture-first when only one worker was available.
                if pipeline_runtime_was_cold:
                    cold_start_prebuffer_ms = env_int(
                        _wa()._LIVE_MIC_COLD_START_PREBUFFER_MS_ENV,
                        6000,
                        minimum=400,
                        maximum=6000,
                    )
                if mic_prewarm_manager is None and pipeline_runtime_was_cold:
                    prewarm_result, prewarm_pending_cancel = await await_with_delayed_cancellation(
                        asyncio.to_thread(
                            self._mic_prewarm.resume_after_active_capture,
                            temporary=True,
                            prebuffer_ms=cold_start_prebuffer_ms,
                        )
                    )
                    cold_start_prewarm_started = bool(prewarm_result)
                    if cold_start_prewarm_started:
                        mic_prewarm_manager = self._mic_prewarm
                        self._start_mic_watchdog()
                    if prewarm_pending_cancel is not None:
                        raise prewarm_pending_cancel
                    check_start_current("during prewarm")

                speechmatics_capture_time_wav_enabled: bool | None = None
                if provider_replay_execution is not None and provider_replay_execution.provider == "microsoft":
                    live_execution_route = {
                        "language": "en-US",
                        "model": _wa().Config.DEFAULT_AZURE_MAI_MODEL,
                        "provider_region": PROVIDER_REPLAY_AZURE_REGION,
                        "custom_vocab": "",
                        "audio_preparation_implementation": (
                            provider_replay_execution.expected_audio_preparation_implementation
                        ),
                    }
                elif str(live_provider or "").strip().lower() == "speechmatics_async":
                    speechmatics_replay = bool(
                        provider_replay_execution is not None and provider_replay_execution.provider == "speechmatics"
                    )
                    configured_batch_endpoint = (
                        (
                            SPEECHMATICS_BATCH_DEFAULT_BASE_URL
                            if speechmatics_replay
                            else _wa().os.getenv(
                                "SCRIBER_SPEECHMATICS_BATCH_BASE_URL",
                                SPEECHMATICS_BATCH_DEFAULT_BASE_URL,
                            )
                        )
                        .strip()
                        .rstrip("/")
                    )
                    custom_batch_endpoint = bool(
                        not speechmatics_replay
                        and speechmatics_batch_endpoint_is_custom(
                            _wa().os.getenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL")
                        )
                    )
                    candidate_requested = (
                        provider_replay_execution.expected_audio_preparation_implementation == "wav_pcm16_file_v1"
                        if speechmatics_replay
                        else _wa()
                        .os.getenv(
                            "SCRIBER_SPEECHMATICS_CAPTURE_TIME_WAV",
                            "0",
                        )
                        .strip()
                        .lower()
                        not in {"0", "false", "no", "off"}
                    )
                    speechmatics_capture_time_wav_enabled = bool(candidate_requested and not custom_batch_endpoint)
                    route_kwargs: dict[str, Any] = {
                        "workload": "live_mic",
                        "provider": "speechmatics_async",
                        "model": "batch-v2",
                        "provider_route": "batch_v2",
                        "transport": "direct_upload",
                        "language": "en-US" if speechmatics_replay else live_language,
                        "language_is_frozen": True,
                        "custom_vocab": "" if speechmatics_replay else _wa().Config.CUSTOM_VOCAB,
                        "custom_endpoint": custom_batch_endpoint,
                        "provider_endpoint_sha256": hashlib.sha256(
                            configured_batch_endpoint.encode("utf-8")
                        ).hexdigest(),
                        "diarization_requested": False,
                    }
                    if not custom_batch_endpoint:
                        route_kwargs.update(
                            {
                                "audio_input_format": AudioInputFormat.WAV_PCM16,
                                "audio_selection_mode": "generated",
                                "audio_preparation_implementation": (
                                    "wav_pcm16_file_v1"
                                    if speechmatics_capture_time_wav_enabled
                                    else "python_reserved_wav_header_v1"
                                ),
                            }
                        )
                    live_execution_route = freeze_provider_route(**route_kwargs).execution_route()

                if (
                    (pipeline_runtime_was_cold or prewarm_start_pending)
                    and mic_prewarm_manager is not None
                    and not cold_start_prewarm_started
                    and provider_replay_execution is None
                ):
                    # Promote the short idle ring before loading Pipecat. An
                    # in-flight idle start also needs this off-loop wait on
                    # warm runtimes, even before a temporary lease is visible.
                    microphone = await asyncio.to_thread(
                        cold_microphone_input,
                        mic_prewarm_manager,
                        service_name=live_provider or "",
                        execution_route=live_execution_route,
                        candidate_enabled=speechmatics_capture_time_wav_enabled,
                        on_audio_level=on_audio_level,
                        on_start_marker=mark_session,
                    )
                    check_start_current("before native capture")
                    early_microphone = microphone
                    # The producer may be waiting for its first live block
                    # before there is a pipeline to receive the Stop.
                    stop_open: asyncio.Future[None] = self._loop.create_future()
                    stop_open.add_done_callback(lambda _: microphone.cancel_pending_start())
                    self._live_mic_import_stop = (start_generation, stop_open)
                    try:
                        await early_microphone.pre_start_capture(startup_buffer_ms=cold_start_prebuffer_ms)
                    finally:
                        self._live_mic_import_stop = None
                    check_start_current("during native capture")
                if pipeline_runtime_was_cold:
                    # The import cannot be cancelled. Stop, lease loss and
                    # caller cancellation must still close this producer now.
                    runtime_load = self._loop.create_task(_load_cold_live_mic_runtime(), name="live_mic_runtime_load")
                    stop_requested: asyncio.Future[None] = self._loop.create_future()
                    self._live_mic_import_stop = (start_generation, stop_requested)
                    try:
                        await asyncio.wait(
                            (runtime_load, lost_during_start, stop_requested), return_when=asyncio.FIRST_COMPLETED
                        )
                    finally:
                        self._live_mic_import_stop = None
                    if not runtime_load.done():
                        raise _LiveMicStartAborted("Live microphone start was cancelled during import")
                    completed_load, runtime_load = runtime_load, None
                    completed_load.result()

                check_start_current("before provider activation")
                if early_microphone is not None:
                    early_microphone.require_intact_startup_audio()

                # Only a validated, explicitly instrumented benchmark may use
                # its legacy title target. Ordinary sessions may change
                # destination only through an accepted stop, never on a result.
                if provider_replay_execution is not None:
                    insertion = provider_replay_execution.injection_target_guard
                elif tauri_hotkey_marker is not None and _wa().Config.INJECT_TARGET_TITLE:
                    from src.injector import InjectionTargetGuard

                    insertion = InjectionTargetGuard(title=_wa().Config.INJECT_TARGET_TITLE)
                else:
                    insertion = DictationInsertion(
                        dictation_target,
                        is_revoked=lambda: rec.step == "Deleting" or self.transcript_was_deleted(session_id),
                    )
                pipeline = _wa()._create_scriber_pipeline(
                    service_name=live_provider,
                    on_status_change=lambda status: self._set_live_pipeline_status(status, session_id=session_id),
                    on_audio_level=on_audio_level,
                    on_transcription=lambda text, is_final: self._on_transcription(
                        text, is_final, session_id=session_id
                    ),
                    on_text_injected=on_text_injected,
                    on_injection_marker=on_injection_marker,
                    on_mic_ready=on_mic_ready,
                    on_silence_timeout=lambda: self._request_live_mic_silence_stop(session_id),
                    on_capture_stopped=on_capture_stopped,
                    on_last_audio_chunk_sent=on_last_audio_chunk_sent,
                    on_audio_start_marker=mark_session,
                    on_provider_replay_fixture_consumed=(
                        on_provider_replay_fixture_consumed if provider_replay_execution is not None else None
                    ),
                    on_error=on_pipeline_error,
                    mic_prewarm_manager=mic_prewarm_manager,
                    enable_speaker_diarization=False,
                    text_injection_enabled=not (post_process and _wa().Config.POST_PROCESSING_ENABLED)
                    and not defer_injection,
                    execution_route=live_execution_route,
                    injection_target_guard=insertion,
                    injection_method_override=("paste" if provider_replay_execution is not None else None),
                    azure_mai_raw_transport=(
                        provider_replay_execution.azure_raw_transport if provider_replay_execution is not None else None
                    ),
                    speechmatics_batch_raw_transport=(
                        provider_replay_execution.speechmatics_batch_raw_transport
                        if provider_replay_execution is not None
                        else None
                    ),
                    azure_mai_capture_time_mp3_enabled=(
                        provider_replay_execution.expected_audio_preparation_implementation
                        == "capture_time_ffmpeg_mp3_v1"
                        if provider_replay_execution is not None and provider_replay_execution.provider == "microsoft"
                        else (
                            _wa().os.getenv("SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3", "1").strip().lower()
                            not in {"0", "false", "no", "off"}
                        )
                    ),
                    speechmatics_capture_time_wav_enabled=(speechmatics_capture_time_wav_enabled),
                    on_provider_response_complete=(
                        (lambda: provider_replay_execution.marker("provider_response_complete"))
                        if provider_replay_execution is not None
                        and provider_replay_execution.provider in {"microsoft", "speechmatics"}
                        # The bounded HTTP reader uses iter_chunked, so aiohttp's
                        # read() trace alone cannot time the end of the body.
                        else lambda: mark_session("provider_response_complete")
                    ),
                    soniox_replay_url=(
                        provider_replay_execution.soniox_url if provider_replay_execution is not None else None
                    ),
                    soniox_replay_final_message_sha256=(
                        provider_replay_execution.soniox_final_message_sha256
                        if provider_replay_execution is not None
                        else None
                    ),
                    on_soniox_last_final_token_received=(
                        (lambda: provider_replay_execution.marker("last_final_token_received"))
                        if provider_replay_execution is not None and provider_replay_execution.provider == "soniox"
                        else None
                    ),
                    soniox_replay_model=(
                        _wa().Config.DEFAULT_SONIOX_RT_MODEL
                        if provider_replay_execution is not None and provider_replay_execution.provider == "soniox"
                        else None
                    ),
                    provider_http_transport=getattr(self, "_provider_http_transport", None),
                    **({"prestarted_microphone": early_microphone} if early_microphone is not None else {}),
                    **({"recording_prebuffer_ms": cold_start_prebuffer_ms} if cold_start_prewarm_started else {}),
                )
                self._mark_hot_path(session_id, "pipeline_constructed")
            except BaseException as start_exc:
                # Ownership is acquired before provider construction so a
                # competing controller cannot leave an unstarted pipeline
                # behind. Constructor cancellation/failure must return every
                # resource claimed before it.
                self._active_provider = None
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
                import_error, rollback_cancel = await await_with_delayed_cancellation(
                    self._rollback_live_mic_start(
                        session_id=session_id,
                        early_microphone=early_microphone,
                        cold_start_prewarm_started=cold_start_prewarm_started,
                        runtime_load=runtime_load,
                        startup_stopped=startup_stopped,
                        lost_during_start=lost_during_start,
                    )
                )
                cancelled = self._live_mic_start_transition_cancelled(start_generation)
                self._finish_live_mic_start_transition(start_generation)
                # The idle worker rejects a still-in-progress start. Schedule
                # only after retiring this generation and its native producer.
                if startup_stopped.result() and not self._shutting_down and not lost_during_start.done():
                    self._resume_idle_mic_prewarm_after_capture()
                self._clear_hot_path_tracer(session_id)
                if rollback_cancel is not None:
                    raise rollback_cancel from None
                if isinstance(start_exc, _LiveMicStartAborted):
                    if import_error is not None:
                        raise import_error from None
                    return None
                # This native error used to arrive from the pipeline worker.
                # Keep its retryable device classification on the earlier path.
                if isinstance(start_exc, RuntimeError) and (code := microphone_start_error_code(str(start_exc))):
                    if cancelled:
                        return None
                    info = self._provider_user_error(code, provider=live_provider)
                    self._set_status("Error")
                    self._notify_live_mic_failure_async(session_id=session_id, error_category=info.category.value)
                    await self.broadcast(self._provider_error_event_from_info(info))
                    return info
                raise

            startup_stopped.set_result(False)
            self._finish_live_mic_start_transition(start_generation)
            with self._current_lock:
                self._current = rec
            self._session_id = session_id
            if defer_injection and predecessor is not None:
                self._live_mic_injection_predecessors[session_id] = predecessor
            self._live_transcribing_visible = False
            if post_process and _wa().Config.POST_PROCESSING_ENABLED:
                self._post_processing_session_ids.add(session_id)
            self._clear_input_warning_state(session_id=session_id, broadcast=True)
            self._set_recording_state(RecordingState.INITIALIZING, context="start_listening")
            self._emit_workflow_event(
                message="Live mic session requested",
                event="api.session.start_requested",
                workflow="live_mic",
                stage="session_start",
                session_id=session_id,
                record=rec,
                milestone=True,
                outcome="started",
                meta={
                    "post_processing": bool(post_process and _wa().Config.POST_PROCESSING_ENABLED),
                    "silero_vad_setting_enabled": bool(getattr(_wa().Config, "SEGMENT_SPEECH_WITH_VAD", False)),
                },
            )
            self._pipeline = pipeline
            self._provider_replay_execution = provider_replay_execution
            self._mark_hot_path(session_id, "pipeline_task_scheduled")
            self._pipeline_task = asyncio.create_task(self._pipeline.start(), name="scriber_pipeline")
            self._pipeline_task.add_done_callback(
                lambda task: self._on_pipeline_done(task, session_id=session_id, capture_stopped=capture_stopped)
            )
            if provider_replay_execution is None:
                self._schedule_live_provider_tls_prewarm(
                    live_provider,
                    post_process=bool(post_process and _wa().Config.POST_PROCESSING_ENABLED),
                    recording=self._pipeline_task,
                )
            self._is_listening = True
            self._arm_duplicate_start_toggle_guard()
            self._start_mic_watchdog()
            self._set_status("Preparing microphone...", session_id=session_id)
            runtime_configuration_getter = getattr(
                pipeline,
                "stt_runtime_configuration",
                None,
            )
            runtime_configuration = (
                runtime_configuration_getter()
                if callable(runtime_configuration_getter)
                else {
                    "provider": live_provider or "unknown",
                    "model": str(getattr(pipeline, "model", "provider-default")),
                    "mode": "unknown",
                    "language": _wa().Config.LANGUAGE or "auto",
                    "sampleRateHz": int(_wa().Config.SAMPLE_RATE),
                    "channels": int(_wa().Config.CHANNELS),
                }
            )
            self._emit_workflow_event(
                message=(
                    "Pipeline session started · "
                    f"provider={runtime_configuration['provider']} · "
                    f"model={runtime_configuration['model']} · "
                    f"mode={runtime_configuration['mode']}"
                ),
                event="pipeline.session.started",
                workflow="live_mic",
                stage="listening",
                component="pipeline",
                session_id=session_id,
                record=rec,
                provider=live_provider,
                milestone=True,
                outcome="started",
                meta=runtime_configuration,
            )
            session_payload = session_started_event(
                rec.to_public(include_content=True),
                session_id=session_id,
            )

        self._spawn_detached(
            self.broadcast(session_payload),
            name="live-mic-session-started-broadcast",
        )
        # Yield one tick so pipeline.start() launches native capture immediately.
        await asyncio.sleep(0)

    async def _rollback_live_mic_start(
        self,
        *,
        session_id: str,
        early_microphone: Any,
        cold_start_prewarm_started: bool,
        runtime_load: asyncio.Task[Any] | None,
        startup_stopped: asyncio.Future[bool],
        lost_during_start: asyncio.Future[None],
    ) -> BaseException | None:
        """Stop the unpublished producer, join its import, then settle the exact claim."""
        confirmed = True
        if early_microphone is not None:
            try:
                await early_microphone.abort_start(resume_idle=not self._shutting_down and not lost_during_start.done())
            except Exception as exc:
                _wa().logger.warning("Cold microphone cleanup warning: {}", type(exc).__name__)
            confirmed = (
                early_microphone.native_audio_stop_confirmed() is True
                and not self._mic_prewarm.requires_capture_cleanup
            )
        if cold_start_prewarm_started:
            try:
                await self._stop_unretained_mic_prewarm(reason="live_mic_cold_start_failed")
            except Exception as exc:
                confirmed = False
                _wa().logger.debug("Cold-start microphone prebuffer cleanup warning: {}", type(exc).__name__)

        import_result = None
        if runtime_load is not None:
            (import_result,) = await asyncio.gather(runtime_load, return_exceptions=True)
        startup_stopped.set_result(confirmed)
        if not confirmed:
            _wa().logger.error("Native-audio claim retained after unconfirmed cold-start cleanup")
            self._pending_live_mic_native_cleanup = (session_id, early_microphone)
            self._schedule_state_snapshot_broadcast()
        else:
            try:
                await _wa()._release_persistent_audio(self)
            except Exception as exc:
                claim = _wa()._audio_admission_owner(self).current
                if claim is not None and claim.owner_kind == "live_mic" and claim.owner_id == session_id:
                    self._pending_live_mic_native_cleanup = (session_id, None)
                    self._schedule_state_snapshot_broadcast()
                _wa().logger.warning(
                    "Native-audio claim cleanup after pipeline construction failed: {}", type(exc).__name__
                )
        return import_result if isinstance(import_result, BaseException) else None

    async def _retry_live_mic_native_cleanup(
        self, *, session_id: str | None = None, release_audio_claim: bool = True
    ) -> bool:
        """Retry the exact producer retained after an unconfirmed stop."""
        stop_owner = object()
        async with self._listening_lock:
            pending = self._pending_live_mic_native_cleanup
            if pending is None or (session_id is not None and pending[0] != session_id):
                return False
            if self._live_mic_stop_owner is not None:
                return False
            self._live_mic_stop_owner = stop_owner
            self._is_stopping = True
            owner_id, pipeline = pending
            claim = _wa()._audio_admission_owner(self).current
            if claim is not None and (claim.owner_kind != "live_mic" or claim.owner_id != owner_id):
                self._live_mic_stop_owner = None
                self._is_stopping = False
                return False

        cleanup_completed = False
        try:
            stop_completed = pipeline is None
            if pipeline is not None:
                try:
                    await asyncio.wait_for(pipeline.stop(), timeout=2.0)
                    stop_completed = True
                except Exception as exc:
                    _wa().logger.warning("Live Mic native cleanup retry warning: {}", type(exc).__name__)
            if (
                _wa()._pipeline_native_audio_stop_confirmation(pipeline, pipeline_stop_completed=stop_completed)
                is not True
            ):
                return False
            try:
                await self._stop_unretained_mic_prewarm(reason="live_mic_native_cleanup_retry")
            except Exception as exc:
                _wa().logger.warning("Live Mic prewarm cleanup retry warning: {}", type(exc).__name__)
                return False
            if release_audio_claim and claim is not None:
                try:
                    await _wa()._release_persistent_audio(self, claim)
                except Exception as exc:
                    _wa().logger.warning("Live Mic admission cleanup retry warning: {}", type(exc).__name__)
                    return False
                if _wa()._audio_admission_owner(self).current is not None:
                    return False
            cleanup_completed = True
            return True
        finally:
            async with self._listening_lock:
                if cleanup_completed and release_audio_claim and self._pending_live_mic_native_cleanup is pending:
                    self._pending_live_mic_native_cleanup = None
                if self._live_mic_stop_owner is stop_owner:
                    self._live_mic_stop_owner = None
                    self._is_stopping = False
                self._schedule_state_snapshot_broadcast()
            if cleanup_completed and release_audio_claim and not self._shutting_down:
                self._resume_idle_mic_prewarm_after_capture()

    async def _emergency_stop_pipeline(
        self,
        *,
        session_id: str | None = None,
        release_audio_claim: bool = True,
        failure_message: str | None = None,
    ) -> bool:
        """Keep native cleanup and failed speech alive when a waiter is cancelled."""
        cleanup = self._emergency_stop_pipeline_owned(
            session_id=session_id,
            release_audio_claim=release_audio_claim,
            failure_message=failure_message,
        )
        finalizer = self._live_mic_finalizer_supervisor.spawn(cleanup, name="live_mic_emergency_stop")
        if finalizer is not None:
            self._live_mic_finalizer_tasks.add(finalizer)
            finalizer.add_done_callback(self._live_mic_finalizer_tasks.discard)
        else:
            # Admission loss can request cleanup after shutdown has sealed the
            # supervisor. Its existing owner must join that cleanup inline.
            result, pending_cancel = await await_with_delayed_cancellation(
                self._emergency_stop_pipeline_owned(
                    session_id=session_id,
                    release_audio_claim=release_audio_claim,
                    failure_message=failure_message,
                )
            )
        if finalizer is not None:
            result, pending_cancel = await await_with_delayed_cancellation(finalizer)
        if pending_cancel is not None:
            raise pending_cancel
        return result

    async def _emergency_stop_pipeline_owned(
        self,
        *,
        session_id: str | None,
        release_audio_claim: bool,
        failure_message: str | None,
    ) -> bool:
        """Stop capture promptly; retain ordered output until its runner is done."""
        if self._pending_live_mic_native_cleanup is not None:
            cleaned_up = await self._retry_live_mic_native_cleanup(
                session_id=session_id, release_audio_claim=release_audio_claim
            )
            self._settle_pending_live_mic_start()
            return cleaned_up
        _wa().logger.warning("Emergency pipeline stop triggered")
        self._emit_workflow_event(
            message="Emergency pipeline stop triggered",
            event="pipeline.emergency_stop.triggered",
            workflow="live_mic",
            stage="emergency_stop",
            level="WARNING",
            session_id=session_id,
            component="pipeline",
            milestone=True,
            outcome="started",
        )
        pipeline = None
        pipeline_task = None
        audio_claim: AudioAdmissionClaim | None = None
        failed_record: TranscriptRecord | None = None
        provider_used: str | None = None
        stop_owner = object()
        owns_stop = False
        pipeline_stop_completed = True
        native_audio_stop_confirmation: bool | None = None
        output_cleanup_ready = asyncio.Event()
        output_finalizer: asyncio.Future[None] | None = None
        output_session_id: str | None = None
        output_predecessor: asyncio.Future[None] | None = None
        retained_length = 0

        def removed() -> bool:
            return failed_record is not None and (
                failed_record.step == "Deleting" or self.transcript_was_deleted(failed_record.id)
            )

        async def finish_output() -> None:
            try:
                await output_cleanup_ready.wait()
                if pipeline_task is not None:
                    await asyncio.gather(pipeline_task, return_exceptions=True)
                # Native capture may be free before the provider runner has
                # drained. Keep the early save, then persist any late finals
                # without moving the old dictation above its successor.
                if failed_record is not None:
                    await self._save_late_live_mic_finals(failed_record, retained_length)
                injector = getattr(pipeline, "text_injector", None)
                if injector is not None:
                    await injector.flush_async()
                insertion = getattr(pipeline, "injection_target_guard", None)
                if output_predecessor is not None and failed_record is not None:
                    # A successor's injector stays disabled for its whole
                    # capture when earlier output was pending at admission.
                    # Preserve its recognized speech in that same order even
                    # after a provider failure, without polishing failed text.
                    await asyncio.shield(output_predecessor)
                    if removed():
                        return
                    await self._inject_live_transcript_text(
                        failed_record.content_text(),
                        record=failed_record,
                        session_id=output_session_id,
                        provider=provider_used,
                        post_processed=False,
                        insertion=insertion,
                    )
                if failed_record is not None:
                    await self._report_skipped_dictation_insertion(failed_record, insertion)
            finally:
                task = asyncio.current_task()
                if output_session_id is not None and task is not None:
                    self._complete_live_mic_finalizer(task, session_id=output_session_id)

        try:
            async with self._listening_lock:
                if session_id is not None and session_id != self._session_id:
                    return False
                # A user stop may already own finalization. Never clear its
                # references or lower the busy gate while it is running.
                if getattr(self, "_live_mic_stop_owner", None) is not None:
                    _wa().logger.debug(
                        "Emergency pipeline stop ignored because a serialized stop is already in progress"
                    )
                    return False

                # Capture release lowers the normal stop gate before provider
                # finalization ends. That finalizer still owns this session's
                # transcript and insertion future; never replace either here.
                if self._session_id in self._live_mic_finalization_done:
                    return False

                self._live_mic_stop_owner = stop_owner
                self._is_stopping = True
                owns_stop = True
                self._live_transcribing_visible = False
                candidate_claim = _wa()._audio_admission_owner(self).current
                if isinstance(candidate_claim, AudioAdmissionClaim):
                    audio_claim = candidate_claim

                # End the session now; its recognized speech is retained as a
                # failed record once native ownership has settled below.
                output_session_id = self._session_id
                with self._current_lock:
                    if self._current and (session_id is None or self._current.id == session_id):
                        failed_record = self._current
                        if output_session_id is not None:
                            self._live_mic_finalizing_records[output_session_id] = failed_record
                    self._current = None

                pipeline = self._pipeline
                pipeline_task = self._pipeline_task
                provider_used = self._active_provider
                if output_session_id is not None:
                    output_predecessor = self._live_mic_injection_predecessors.get(output_session_id)
                    # Publish the output barrier before releasing native capture.
                    # A slow old clipboard drain must precede a new recording's
                    # text even after the emergency stop's bounded runner join.
                    self._live_mic_insertion_done[output_session_id] = self._loop.create_future()
                    self._live_mic_finalization_done[output_session_id] = self._loop.create_future()
                    output_finalizer = self._live_mic_finalizer_supervisor.spawn(
                        finish_output(), name="live_mic_emergency_output"
                    )
                    if output_finalizer is not None:
                        self._live_mic_finalizer_tasks.add(output_finalizer)
                        output_finalizer.add_done_callback(self._live_mic_finalizer_tasks.discard)
                self._is_listening = False
                self._pipeline = None
                self._pipeline_task = None
                self._active_provider = None
                self._clear_input_warning_state(session_id=session_id, broadcast=True)
                self._session_id = None
                self._set_recording_state(RecordingState.FAILED, context="emergency_stop")
                self._set_recording_state(RecordingState.IDLE, context="emergency_stop")
                self._clear_hot_path_tracer(session_id)
                if session_id is not None:
                    self._post_processing_session_ids.discard(session_id)

            # Stop the previous pipeline instance outside the lock.
            if pipeline:
                pipeline_stop_completed = False
                try:
                    await asyncio.wait_for(pipeline.stop(), timeout=2.0)
                    pipeline_stop_completed = True
                except TimeoutError:
                    _wa().logger.warning("Emergency stop timeout - forcing cleanup")
                except Exception as e:
                    _wa().logger.debug("Emergency stop warning: {}", type(e).__name__)

            # Cancel previous pipeline task if still running.
            if pipeline_task and not pipeline_task.done():
                pipeline_task.cancel()
                with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(pipeline_task), timeout=1.0)
        except Exception as e:
            pipeline_stop_completed = False
            _wa().logger.error("Emergency stop error: {}", type(e).__name__)
        finally:
            if owns_stop:
                native_audio_stop_confirmation = _wa()._pipeline_native_audio_stop_confirmation(
                    pipeline,
                    pipeline_stop_completed=pipeline_stop_completed,
                )
                native_audio_stop_confirmation = await self._confirm_live_mic_capture_cleanup(
                    session_id=output_session_id,
                    claim=audio_claim,
                    pipeline=pipeline,
                    native_stopped=native_audio_stop_confirmation,
                )
                try:
                    # Release only the claim captured by this exact session. A
                    # stale cleanup must never release a later recording's claim.
                    try:
                        if release_audio_claim and audio_claim is not None and native_audio_stop_confirmation is True:
                            await _wa()._release_persistent_audio(self, audio_claim)
                        elif release_audio_claim and audio_claim is not None:
                            _wa().logger.error(
                                "Persistent native-audio admission retained after unconfirmed native emergency stop"
                            )
                    finally:
                        resume_idle_prewarm = False
                        async with self._listening_lock:
                            if getattr(self, "_live_mic_stop_owner", None) is stop_owner:
                                self._live_mic_stop_owner = None
                                self._is_stopping = False
                                resume_idle_prewarm = True
                                self._schedule_state_snapshot_broadcast()

                        if resume_idle_prewarm and native_audio_stop_confirmation is True:
                            # Schedule the replacement idle capture only after
                            # releasing the serialized stop gate. The scheduling
                            # helper treats an active stop as an active capture and
                            # deliberately pauses prewarm. Calling it before this
                            # state transition therefore stopped the overlap-first
                            # prewarm that pipeline cleanup had just made ready,
                            # leaving the next hotkey on a cold WASAPI route and
                            # prone to a first-live-frame timeout.
                            self._resume_idle_mic_prewarm_after_capture()
                        if resume_idle_prewarm:
                            self._settle_pending_live_mic_start()
                finally:
                    try:
                        if failed_record is not None:
                            if failure_message is None:
                                failure_message = self._provider_user_error(
                                    RuntimeError("Live microphone session stopped unexpectedly."),
                                    provider=provider_used,
                                ).message
                            try:
                                retained_length = len(failed_record.content_text())
                                await self._persist_failed_live_mic_record(
                                    failed_record, step=failure_message, reason="pipeline_failed"
                                )
                            except Exception as exc:
                                # Persistence must not turn a confirmed native stop into a
                                # retained audio lease for the loss handler.
                                _wa().logger.warning(
                                    "Failed Live Mic record persistence after emergency stop: {}", type(exc).__name__
                                )
                    finally:
                        output_cleanup_ready.set()
                        if output_session_id is not None and output_finalizer is None:
                            # A sealed shutdown supervisor cannot take new work;
                            # this admitted cleanup owner must finish it itself.
                            await finish_output()
        return bool(owns_stop and native_audio_stop_confirmation is True)
