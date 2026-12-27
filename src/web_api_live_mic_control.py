"""Live microphone start/stop state machine, session stop, global hotkeys, and push-to-talk loop."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from src import cohere_model as cohere
from src.api.live_mic_routes import LiveMicOutcome, LiveMicStartCommand, PushToTalkCommand
from src.core.provider_errors import ProviderUserError
from src.core.rest_contracts import REST_API_VERSION
from src.core.state_machine import RecordingState
from src.core.ws_contracts import session_finished_event, status_event, transcribing_event, version_event_payload
from src.data.audio_admission_store import AudioAdmissionClaim
from src.runtime.audio_admission import same_claim
from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.dictation_target import DictationInsertion, DictationTarget, capture_dictation_target
from src.runtime.env_values import env_float
from src.runtime.provider_replay import (
    PROVIDER_REPLAY_MANUAL_STOP_VISIBLE_HOLD_SECONDS,
    ProviderReplayConflict,
    ProviderReplayError,
)
from src.web_api_models import TranscriptRecord

_LIVE_MIC_RUNNER_DRAIN_SECONDS = 1.0


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiLiveMicControlMixin:
    """Live microphone start/stop state machine, session stop, global hotkeys, and push-to-talk loop."""

    # Each controller advances its own counter on the first unscoped Stop.
    _live_mic_stop_epoch: int = 0
    _live_mic_import_stop: tuple[int, asyncio.Future[None]] | None = None

    def _live_mic_stop_timeout_seconds(
        self,
        *,
        current: TranscriptRecord | None,
        async_finalization: bool,
        quiet_recording: bool,
        service_name: str = "",
        local_model: str | None = None,
    ) -> float | None:
        elapsed = 0.0
        if current is not None and current._started_at_monotonic is not None:
            elapsed = max(0.0, _wa().time.monotonic() - current._started_at_monotonic)
        if service_name == "onnx_local":
            # The CPU-only Q4 recognizer can take over half the audio duration,
            # plus the first session load. This is a ceiling, not a required wait.
            budget = (
                max(45.0, 30.0 + elapsed)
                if (local_model or _wa().Config.ONNX_MODEL) == cohere.MODEL_ID
                else max(30.0, 8.0 + elapsed * 0.35)
            )
            return min(_wa()._LIVE_MIC_ASYNC_STOP_TIMEOUT_MAX_SECONDS, budget)
        if not async_finalization:
            return None
        if quiet_recording:
            return env_float(_wa()._LIVE_MIC_SILENT_STOP_TIMEOUT_ENV, 4.0, minimum=1.0, maximum=30.0)

        ceiling = (
            90.0
            if service_name in _wa()._LIVE_MIC_STREAMING_ASYNC_STOP_SERVICES
            else _wa()._LIVE_MIC_ASYNC_STOP_TIMEOUT_MAX_SECONDS
        )
        dynamic_default = min(ceiling, max(12.0, 8.0 + elapsed * 0.35))
        return env_float(
            _wa()._LIVE_MIC_ASYNC_STOP_TIMEOUT_ENV,
            dynamic_default,
            minimum=5.0,
            maximum=_wa()._LIVE_MIC_ASYNC_STOP_TIMEOUT_MAX_SECONDS,
        )

    def _on_background_stop_done(self, task: asyncio.Task) -> None:
        owns_background_stop = self._background_stop_task is task
        if owns_background_stop:
            self._background_stop_task = None
        try:
            stop_error = task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.warning("Background live mic stop failed: {}", type(exc).__name__)
            return
        # A canceled startup may never create a pipeline. Its no-op stop then
        # has no capture-stopped/finalization callback to admit a newer start
        # that arrived while the background stop still owned the gate.
        if (
            owns_background_stop
            and stop_error is None
            and self._pending_live_mic_start is not None
            and not self._shutting_down
            and not self._is_listening
            and not self._is_stopping
            and _wa()._audio_admission_owner(self).current is None
        ):
            self._spawn_detached(self._start_pending_live_mic(), name="live_mic_continuation_start")

    def _queue_live_mic_start(
        self,
        *,
        post_process: bool = False,
        tauri_hotkey_marker: dict[str, Any] | None = None,
        push_to_talk: PushToTalkCommand | None = None,
        dictation_target: DictationTarget | None = None,
    ) -> None:
        if self._shutting_down:
            return
        pending = self._pending_live_mic_start
        if pending is not None and pending.push_to_talk is None:
            return
        self._pending_live_mic_start = LiveMicStartCommand(
            post_process=post_process,
            tauri_hotkey_marker=tauri_hotkey_marker,
            provider_replay_activation=False,
            push_to_talk=push_to_talk,
            dictation_target=dictation_target,
        )
        self._pending_hotkey_toggle = True
        self._schedule_state_snapshot_broadcast()

    def _cancel_pending_live_mic_start(self) -> bool:
        pending = self._pending_live_mic_start is not None
        self._pending_live_mic_start = None
        self._pending_hotkey_toggle = False
        if pending:
            self._schedule_state_snapshot_broadcast()
        return pending

    def _settle_pending_live_mic_start(self) -> None:
        """After an emergency stop, start the queued dictation or drop it.

        No later callback looks at a command queued during an emergency stop. Left
        alone, it records nothing and the next press only cancels it.
        """
        if self._pending_live_mic_start is None or self._shutting_down:
            return
        if self._is_listening or self._is_stopping:
            return  # Another owner is active and settles the command itself.
        if _wa()._audio_admission_owner(self).current is None:
            self._spawn_detached(self._start_pending_live_mic(), name="live_mic_continuation_start")
        else:
            self._cancel_pending_live_mic_start()

    async def _start_pending_live_mic(self) -> None:
        command = self._pending_live_mic_start
        if command is not None and not self._shutting_down:
            # This command already passed native edge ordering at ingress.
            # Keep it cancellable until start_listening owns admission.
            await self._execute_live_mic_start(command, queued=True)

    def _request_live_mic_silence_stop(self, session_id: str) -> None:
        if session_id == self._session_id and self._is_listening and not self._is_stopping:
            insertion = getattr(self._pipeline, "injection_target_guard", None)
            if isinstance(insertion, DictationInsertion) and insertion.target is not None:
                self._bind_dictation_stop(capture_dictation_target())
            self.request_async_stop_listening(expected_session_id=session_id)

    def _bind_dictation_stop(self, target: DictationTarget | None) -> None:
        """Bind only the admitted capture, before provider or scheduling delays."""
        if not self._is_listening or self._is_stopping:
            return
        if self._background_stop_task is not None and not self._background_stop_task.done():
            return
        insertion = getattr(self._pipeline, "injection_target_guard", None)
        if isinstance(insertion, DictationInsertion):
            insertion.bind_stop(target)

    async def _confirm_live_mic_capture_cleanup(
        self, *, session_id: str | None, claim: AudioAdmissionClaim | None, pipeline: Any, native_stopped: bool | None
    ) -> bool | None:
        """Only the current claim may close the manager's unadopted recording buffer."""
        if claim is None:
            return native_stopped
        if (
            claim.owner_kind != "live_mic"
            or claim.owner_id != session_id
            or not same_claim(_wa()._audio_admission_owner(self).current, claim)
        ):
            # A completed early release can already have a successor.
            return None
        self._pending_live_mic_native_cleanup = (claim.owner_id, pipeline)
        if native_stopped is True and getattr(self._mic_prewarm, "requires_capture_cleanup", False) is True:
            try:
                await self._stop_unretained_mic_prewarm(reason="live_mic_stopped_before_adoption")
            except Exception as exc:
                _wa().logger.warning("Recording prebuffer stop was not confirmed: {}", type(exc).__name__)
                return False
        return native_stopped

    async def _on_live_mic_capture_stopped(
        self, *, session_id: str, pipeline: Any, capture_stopped: asyncio.Event
    ) -> None:
        """Release only confirmed native capture; provider work keeps its own session."""
        if _wa()._pipeline_native_audio_stop_confirmation(pipeline, pipeline_stop_completed=False) is not True:
            return
        async with self._listening_lock:
            if session_id != self._session_id or not self._is_stopping:
                return
            if getattr(self._mic_prewarm, "requires_capture_cleanup", False) is True:
                # The pipeline never adopted this recording's native ring.
                # Keep admission until the stop owner closes it below.
                return
            claim = _wa()._audio_admission_owner(self).current
            if claim is not None and (claim.owner_kind != "live_mic" or claim.owner_id != session_id):
                return
            stop_owner = self._live_mic_stop_owner
            capture_stopped.set()

        # A concurrent lease-loss handler needs the capture lock to inspect
        # this stop. Keep the busy gate up until durable release settles.
        if claim is not None:
            try:
                await _wa()._release_persistent_audio(self, claim)
            except Exception as exc:
                _wa().logger.warning("Early Live Mic admission release deferred: {}", type(exc).__name__)
                return
        async with self._listening_lock:
            if (
                session_id != self._session_id
                or not self._is_stopping
                or self._live_mic_stop_owner is not stop_owner
                or _wa()._audio_admission_owner(self).current is not None
            ):
                return
            self._is_stopping = False
            self._live_mic_stop_owner = None
            self._background_stop_task = None
            if self._pending_live_mic_start is not None and not self._shutting_down:
                self._spawn_detached(self._start_pending_live_mic(), name="live_mic_continuation_start")

    def _complete_live_mic_insertion(self, *, session_id: str) -> None:
        """Release only sealed session output, independent of later persistence.

        A failed middle session must retain its predecessor in the insertion
        chain even after its own finalizer exits. Callbacks own no new tasks;
        shutdown continues to join the original finalizer tasks.
        """
        completed = self._live_mic_insertion_done.get(session_id)
        if completed is None:
            return
        predecessor = self._live_mic_injection_predecessors.get(session_id)

        def release(_predecessor: asyncio.Future[None] | None = None) -> None:
            if self._live_mic_insertion_done.get(session_id) is completed:
                self._live_mic_insertion_done.pop(session_id, None)
            if not completed.done():
                completed.set_result(None)

        if predecessor is not None and not predecessor.done():
            predecessor.add_done_callback(release)
        else:
            release()

    def _complete_live_mic_finalizer(self, task: asyncio.Task, *, session_id: str) -> None:
        self._complete_live_mic_insertion(session_id=session_id)
        self._live_mic_finalizer_tasks.discard(task)
        self._live_mic_finalizing_records.pop(session_id, None)
        self._live_mic_injection_predecessors.pop(session_id, None)
        completed = self._live_mic_finalization_done.pop(session_id, None)
        if completed is not None and not completed.done():
            completed.set_result(None)

    async def _save_late_live_mic_finals(self, record: TranscriptRecord, retained_length: int) -> None:
        """Only extend the old history entry. Never reopen its insertion or move it above a successor."""
        if record.step == "Deleting" or self.transcript_was_deleted(record.id):
            return
        if len(record.content_text()) <= retained_length:
            return
        await self._save_transcript_to_db_async(record)
        if record.step != "Deleting" and not self.transcript_was_deleted(record.id):
            await self._broadcast_history_updated(record=record, reason="pipeline_failed")

    def _retain_slow_runner_finals(
        self,
        stop_owner: object,
        runner: asyncio.Task,
        record: TranscriptRecord,
        retained_length: int,
        insertion: object,
    ) -> None:
        """Release ordered insertion now, retaining the old callback destination until the runner exits."""
        owner = self._live_mic_finalizer_owners.get(stop_owner)
        if owner is None:
            return
        session_id, finalizer = owner

        async def retain() -> None:
            await asyncio.gather(runner, return_exceptions=True)
            await self._save_late_live_mic_finals(record, retained_length)
            if not retained_length:
                # The original failure had no words to copy. Notify once,
                # only after the first actual words have been retained.
                await self._report_skipped_dictation_insertion(record, insertion)

        # Retain the runner under the controller's bounded shutdown drain.
        # If shutdown already sealed admission, the original owner cleans up.
        tail = self._spawn_detached(retain(), name="live_mic_late_finals")
        if tail is not None:
            self._live_mic_finalizer_owners.pop(stop_owner)
            self._complete_live_mic_insertion(session_id=session_id)
            runner.add_done_callback(lambda _: self._complete_live_mic_finalizer(finalizer, session_id=session_id))

    def _begin_live_mic_start_transition(self) -> int:
        self._live_mic_start_generation += 1
        generation = self._live_mic_start_generation
        self._live_mic_start_in_progress_generation = generation
        self._live_mic_cancel_start_generation = None
        # Rust/Windows can deliver the same physical hotkey edge more than
        # once. Start the existing duplicate-toggle grace period at acceptance
        # rather than only after provider construction, while keeping the
        # explicit Stop endpoint able to cancel immediately.
        self._arm_duplicate_start_toggle_guard()
        current = asyncio.current_task()
        self._live_mic_start_task = current if isinstance(current, asyncio.Task) else None
        if isinstance(current, asyncio.Task):
            current.add_done_callback(
                lambda task, generation=generation: self._on_live_mic_start_task_done(
                    task,
                    generation,
                )
            )
        return generation

    def _on_live_mic_start_task_done(
        self,
        task: asyncio.Task,
        generation: int,
    ) -> None:
        """Fail-safe cleanup for early returns and unexpected start errors."""

        if self._live_mic_start_task is task:
            self._live_mic_start_task = None
        if self._live_mic_start_in_progress_generation == generation:
            self._live_mic_start_in_progress_generation = None
        if self._live_mic_cancel_start_generation == generation:
            self._live_mic_cancel_start_generation = None

    def _cancel_live_mic_start_transition(self) -> bool:
        generation = getattr(self, "_live_mic_start_in_progress_generation", None)
        if generation is None:
            return False
        self._live_mic_cancel_start_generation = generation
        pending = self._live_mic_import_stop
        if pending is not None and pending[0] == generation and not pending[1].done():
            pending[1].set_result(None)
        return True

    def _revoke_live_mic_starts(self, *, push_to_talk_only: bool = False) -> bool:
        """Invalidate prior waiters, queued commands, and the admitted start at Stop ingress."""
        # A release already invalidates its waiting press through gesture
        # ownership. It cannot revoke a separate button or toggle command.
        if not push_to_talk_only:
            self._live_mic_stop_epoch += 1
        pending = self._pending_live_mic_start
        if not push_to_talk_only or (pending is not None and pending.push_to_talk is not None):
            self._cancel_pending_live_mic_start()
        return self._cancel_live_mic_start_transition()

    def _live_mic_start_transition_cancelled(self, generation: int) -> bool:
        return bool(self._shutting_down or self._live_mic_cancel_start_generation == generation)

    def _finish_live_mic_start_transition(self, generation: int) -> None:
        if self._live_mic_start_in_progress_generation == generation:
            self._live_mic_start_in_progress_generation = None
        if self._live_mic_cancel_start_generation == generation:
            self._live_mic_cancel_start_generation = None
        current = asyncio.current_task()
        if self._live_mic_start_task is current:
            self._live_mic_start_task = None

    def _mark_live_mic_stop_requested(
        self,
        *,
        timestamp_ns: int | None = None,
    ) -> None:
        """Record stop intent at the earliest controller ingress boundary."""

        session_id = self._session_id
        if not session_id or not (self._is_listening or self._is_stopping):
            return
        self._mark_hot_path(
            session_id,
            "stop_requested",
            timestamp_ns=(timestamp_ns if timestamp_ns is not None else _wa().time.perf_counter_ns()),
        )
        replay_execution = self._provider_replay_execution
        if replay_execution is not None and replay_execution.session_id == session_id:
            with contextlib.suppress(ProviderReplayError):
                replay_execution.marker("stop_requested")

    def _attest_provider_replay_manual_stop_request(self) -> None:
        """Bind the private UI Stop ingress before scheduling finalization."""

        replay_execution = self._provider_replay_execution
        if replay_execution is None or not replay_execution.manual_stop_required:
            return
        session_id = self._session_id
        if session_id is None or replay_execution.session_id is None or not self._is_listening or self._is_stopping:
            raise ProviderReplayConflict("provider replay manual stop session is not active")
        replay_execution.attest_manual_stop_request(session_id)

    async def start_live_mic(self, command: LiveMicStartCommand) -> LiveMicOutcome:
        """Start one validated Live Mic command and project its public result."""

        marker = command.push_to_talk
        if marker is not None:
            previous = self._push_to_talk_owner
            if not self._accept_push_to_talk_start(marker):
                return LiveMicOutcome(status=200, payload={**self.get_state(), "pushToTalkIgnored": True})
            if (
                previous is not None
                and previous.gesture_id != marker.gesture_id
                and (self._is_listening or self._live_mic_start_in_progress_generation is not None)
            ):
                # Press B overtook release A. Retire A before waiting for
                # admission so B cannot inherit its capture or destination.
                # The normal continuation path rechecks B's ownership.
                self._bind_dictation_stop(None)
                self.request_async_stop_listening(push_to_talk_only=True)
        return await self._execute_live_mic_start(command)

    def _accept_push_to_talk_start(self, marker: PushToTalkCommand) -> bool:
        # Native press/release workers can reach HTTP in either order. Record
        # accepted edges before any await, and never take over a UI recording.
        if marker.revision <= self._push_to_talk_revision:
            return False
        self._push_to_talk_revision = marker.revision
        pending = self._pending_live_mic_start
        if pending is not None and pending.push_to_talk is None:
            return False
        starting = self._live_mic_start_in_progress_generation
        uncancelled_start = starting is not None and starting != self._live_mic_cancel_start_generation
        if (self._is_listening or uncancelled_start) and self._push_to_talk_owner is None:
            return False
        self._push_to_talk_owner = marker
        return True

    async def _execute_live_mic_start(self, command: LiveMicStartCommand, *, queued: bool = False) -> LiveMicOutcome:

        start_kwargs: dict[str, Any] = {
            "tauri_hotkey_marker": command.tauri_hotkey_marker,
        }
        if queued:
            start_kwargs["queued_command"] = command
        if command.post_process:
            start_kwargs["post_process"] = True
        if command.push_to_talk is not None:
            start_kwargs["push_to_talk"] = command.push_to_talk
        if command.dictation_target is not None:
            start_kwargs["dictation_target"] = command.dictation_target
        start_error = await self.start_listening(**start_kwargs)
        if start_error is not None:
            return LiveMicOutcome(
                status=400,
                payload=version_event_payload(self._provider_error_event_from_info(start_error)),
            )
        return LiveMicOutcome(
            status=202 if self._pending_live_mic_start is not None else 200,
            payload={
                **self.get_state(),
                **(
                    {"pushToTalkIgnored": True}
                    if command.push_to_talk is not None and self._push_to_talk_owner != command.push_to_talk
                    else {}
                ),
            },
        )

    async def resolve_live_mic_toggle(
        self, *, dictation_target: DictationTarget | None = None
    ) -> LiveMicOutcome | None:
        """Resolve an active toggle, or return ``None`` when it should start."""

        if self._pending_live_mic_start is not None:
            self._revoke_live_mic_starts()
            return LiveMicOutcome(status=200, payload=self.get_state())
        if self._is_stopping:
            return None
        if not (self._live_mic_start_in_progress_generation is not None or self._is_listening):
            return None
        if self._should_ignore_duplicate_start_toggle():
            start_task = self._live_mic_start_task
            if start_task is not None and start_task is not asyncio.current_task() and not start_task.done():
                await asyncio.shield(start_task)
            payload = self.get_state()
            payload["stopAccepted"] = False
            payload["finalizing"] = False
            payload["duplicateStartIgnored"] = True
            return LiveMicOutcome(status=200, payload=payload)
        accepted = self.request_background_stop_listening(dictation_target=dictation_target)
        payload = self.get_state()
        payload["stopAccepted"] = bool(accepted)
        payload["finalizing"] = True
        return LiveMicOutcome(status=202, payload=payload)

    async def stop_live_mic(self) -> LiveMicOutcome:
        """Stop Live Mic and project its public result."""

        self._bind_dictation_stop(None)
        # Use the same synchronous revocation and continuation gate as
        # /stop-request, then wait for the cleanup this request scheduled.
        outcome = self.request_async_stop_listening()
        if not outcome["stopAccepted"]:
            return LiveMicOutcome(status=503, payload={"apiVersion": REST_API_VERSION, **outcome})
        stop_error = None
        if outcome["stopScheduled"] and self._background_stop_task is not None:
            stop_error, pending_cancel = await await_with_delayed_cancellation(self._background_stop_task)
            if pending_cancel is not None:
                raise pending_cancel
        if stop_error is not None:
            return LiveMicOutcome(
                status=400,
                payload=version_event_payload(self._provider_error_event_from_info(stop_error)),
            )
        return LiveMicOutcome(status=200, payload=self.get_state())

    def request_live_mic_stop(
        self,
        push_to_talk: PushToTalkCommand | None = None,
        *,
        expected_session_id: str | None = None,
        dictation_target: DictationTarget | None = None,
    ) -> LiveMicOutcome:
        """Acknowledge one non-blocking Live Mic stop request."""

        # An overlay click may reach us after a new capture has already
        # started. Check ownership before touching any pending start or stop.
        if expected_session_id is not None and expected_session_id != self._session_id:
            return LiveMicOutcome(
                status=409,
                payload={"apiVersion": REST_API_VERSION, "message": "The dictation has changed."},
            )

        if push_to_talk is not None:
            owner = self._push_to_talk_owner
            if push_to_talk.revision <= self._push_to_talk_revision:
                return LiveMicOutcome(
                    status=202,
                    payload={"apiVersion": REST_API_VERSION, "stopAccepted": True, "pushToTalkIgnored": True},
                )
            self._push_to_talk_revision = push_to_talk.revision
            # A newer release also supersedes an older PTT capture when the
            # intervening press itself is delayed. UI-owned captures have no
            # gesture owner and must remain untouched.
            if owner is None:
                return LiveMicOutcome(
                    status=202,
                    payload={"apiVersion": REST_API_VERSION, "stopAccepted": True, "pushToTalkIgnored": True},
                )
            if owner.gesture_id != push_to_talk.gesture_id:
                # A later release may retire an older capture, but its focus
                # belongs to a different gesture.
                dictation_target = None
            self._push_to_talk_owner = None

        def schedule_stop() -> dict[str, bool]:
            if push_to_talk is not None:
                return self.request_async_stop_listening(
                    expected_session_id=expected_session_id, push_to_talk_only=True
                )
            return self.request_async_stop_listening(expected_session_id=expected_session_id)

        replay_execution = self._provider_replay_execution
        try:
            self._attest_provider_replay_manual_stop_request()
        except ProviderReplayError as exc:
            if replay_execution is not None:
                replay_execution.fail("manual_stop_missing")
            schedule_stop()
            return LiveMicOutcome(status=409, payload={"message": str(exc)})
        self._bind_dictation_stop(dictation_target)
        outcome = schedule_stop()
        payload = {
            "apiVersion": REST_API_VERSION,
            **outcome,
            "finalizing": bool(outcome["stopScheduled"] or outcome["alreadyFinalizing"]),
            "sessionId": self._session_id,
        }
        return LiveMicOutcome(
            status=202 if outcome["stopAccepted"] else 503,
            payload=payload,
        )

    def request_async_stop_listening(
        self, *, expected_session_id: str | None = None, push_to_talk_only: bool = False
    ) -> dict[str, bool]:
        """Schedule an explicit Live Mic stop without waiting for finalization.

        This path is intentionally distinct from a toggle.  A repeated stop
        request while finalization is already running is idempotent and must
        never arm ``_pending_hotkey_toggle`` (which would start a new session
        after the current one finishes).
        """
        if self._loop.is_closed():
            return {
                "stopAccepted": False,
                "stopScheduled": False,
                "alreadyFinalizing": False,
                "alreadyStopped": False,
            }

        # A session-scoped click cannot revoke a later start. An unscoped
        # Stop must reach lock waiters even when no session is published yet
        # or a previous stop is still finalizing.
        start_in_progress = False
        if expected_session_id is None:
            start_in_progress = self._revoke_live_mic_starts(push_to_talk_only=push_to_talk_only)
        self._mark_live_mic_stop_requested()

        background_stop_active = bool(self._background_stop_task is not None and not self._background_stop_task.done())
        if background_stop_active or self._is_stopping:
            return {
                "stopAccepted": True,
                "stopScheduled": False,
                "alreadyFinalizing": True,
                "alreadyStopped": False,
            }

        if not self._is_listening and not start_in_progress and self._pending_live_mic_native_cleanup is None:
            return {
                "stopAccepted": True,
                "stopScheduled": False,
                "alreadyFinalizing": False,
                "alreadyStopped": True,
            }

        # A queued Pipecat StartFrame can run before the finalizer's first
        # turn. Stop may only seal the session that accepted the command.
        if (
            self._is_listening
            and (expected_session_id is None or expected_session_id == self._session_id)
            and callable(cancel := getattr(self._pipeline, "cancel_pending_start", None))
        ):
            cancel()

        # stop_listening waits behind the ownership transition. When startup
        # observes cancellation it becomes an idempotent no-op; if activation
        # already won the race it finalizes that session normally.
        self._background_stop_task = self._loop.create_task(
            self.stop_listening(expected_session_id=expected_session_id),
            name="live_mic_background_stop",
        )
        self._background_stop_task.add_done_callback(self._on_background_stop_done)
        return {
            "stopAccepted": True,
            "stopScheduled": True,
            "alreadyFinalizing": False,
            "alreadyStopped": False,
        }

    def request_background_stop_listening(self, *, dictation_target: DictationTarget | None = None) -> bool:
        if self._loop.is_closed():
            return False
        if self._live_mic_start_in_progress_generation is None:
            if self._is_stopping:
                self._queue_live_mic_start()
                return True
            if not self._is_listening or self._should_ignore_duplicate_start_toggle():
                return False
        self._bind_dictation_stop(dictation_target)
        return self.request_async_stop_listening()["stopAccepted"]

    def _arm_duplicate_start_toggle_guard(self) -> None:
        if self._live_toggle_start_grace_seconds <= 0:
            self._ignore_toggle_stop_until = 0.0
            return
        self._ignore_toggle_stop_until = _wa().time.monotonic() + self._live_toggle_start_grace_seconds

    def _should_ignore_duplicate_start_toggle(self) -> bool:
        start_in_progress = self._live_mic_start_in_progress_generation is not None
        if (not self._is_listening and not start_in_progress) or self._is_stopping:
            return False
        if self._ignore_toggle_stop_until <= 0:
            return False
        if _wa().time.monotonic() > self._ignore_toggle_stop_until:
            return False
        if not start_in_progress:
            state = self._recording_state_machine.state
            if state not in {RecordingState.INITIALIZING, RecordingState.RECORDING}:
                return False
        now = _wa().time.monotonic()
        if now - self._last_duplicate_start_toggle_log >= 1.0:
            self._last_duplicate_start_toggle_log = now
            _wa().logger.info("Ignoring duplicate live mic toggle during startup grace window.")
        return True

    def _admit_live_mic_finalizer(
        self, *, expected_session_id: str | None = None
    ) -> asyncio.Future[ProviderUserError | None] | None:
        """Register cleanup before it can wait on another capture transition."""
        stop_owner = object()

        async def finalize() -> ProviderUserError | None:
            try:
                return await self._stop_listening_session(stop_owner, expected_session_id=expected_session_id)
            finally:
                owned = self._live_mic_finalizer_owners.pop(stop_owner, None)
                if owned is not None:
                    session_id, task = owned
                    self._complete_live_mic_finalizer(task, session_id=session_id)

        finalizer = self._live_mic_finalizer_supervisor.spawn(finalize(), name="live_mic_finalize")
        if finalizer is not None:
            self._live_mic_finalizer_tasks.add(finalizer)
            finalizer.add_done_callback(self._live_mic_finalizer_tasks.discard)
        return finalizer

    async def stop_listening(self, *, expected_session_id: str | None = None) -> ProviderUserError | None:
        # An HTTP disconnect or cancelled hotkey waiter cannot abandon audio,
        # transcript persistence, or ordered injection owned by this stop.
        finalizer = self._admit_live_mic_finalizer(expected_session_id=expected_session_id)
        if finalizer is None:
            return None
        result, pending_cancel = await await_with_delayed_cancellation(finalizer)
        if pending_cancel is not None:
            raise pending_cancel
        return result

    @contextlib.asynccontextmanager
    async def _concurrent_stop_status(self, status: dict[str, Any] | None) -> AsyncIterator[None]:
        # Start first so the per-client send lock preserves UI ordering. Join
        # before reporting failure/completion, but never gate text on a WebView.
        notification = (
            asyncio.create_task(self.broadcast(status), name="live-mic-stop-status", eager_start=True)
            if status is not None
            else None
        )
        try:
            yield
        finally:
            if notification is not None:
                try:
                    await notification
                except Exception as exc:
                    _wa().logger.warning("Live mic stop status delivery failed: {}", type(exc).__name__)

    @staticmethod
    async def _stop_live_pipeline(pipeline: Any, *, silent: bool, timeout_secs: float | None) -> None:
        if silent:
            await pipeline.cancel_silent_recording()
            return
        try:
            await pipeline.stop(timeout_secs=timeout_secs)
        except TypeError as exc:
            if "timeout_secs" not in str(exc) and "unexpected keyword" not in str(exc):
                raise
            await pipeline.stop()

    async def _stop_listening_session(
        self, stop_owner: object, *, expected_session_id: str | None = None
    ) -> ProviderUserError | None:
        if expected_session_id is not None and expected_session_id != self._session_id:
            return None
        # A stop that is still releasing its capture also holds this marker.
        # Only cleanup that no stop owns any more has failed and needs a retry.
        if self._pending_live_mic_native_cleanup is not None and self._live_mic_stop_owner is None:
            if await self._retry_live_mic_native_cleanup():
                return None
            claim = _wa()._audio_admission_owner(self).current
            return _wa()._live_mic_admission_conflict_info(self, claim) if claim is not None else None
        self._mark_live_mic_stop_requested()
        # Acquire lock for entire operation - no parallel start/stop allowed
        async with self._listening_lock:
            # The capture can change while a finalizer waits for admission.
            if not self._is_listening or (expected_session_id is not None and self._session_id != expected_session_id):
                return None

            # Mark that we're stopping
            self._is_stopping = True
            self._is_listening = False  # Prevent any new operations
            self._ignore_toggle_stop_until = 0.0

            # Capture current pipeline references
            pipeline = self._pipeline
            insertion = getattr(pipeline, "injection_target_guard", None)
            pipeline_task = self._pipeline_task
            with self._current_lock:
                current = self._current
            session_id = self._session_id
            task = asyncio.current_task()
            if session_id is not None and task is not None:
                self._live_mic_finalizer_owners[stop_owner] = (session_id, task)
                self._live_mic_finalization_done[session_id] = self._loop.create_future()
                self._live_mic_insertion_done[session_id] = self._loop.create_future()
                if current is not None:
                    self._live_mic_finalizing_records[session_id] = current
            self._live_mic_stop_owner = stop_owner
            audio_claim = _wa()._audio_admission_owner(self).current
            provider_used = self._active_provider
            provider_replay_execution = (
                self._provider_replay_execution
                if self._provider_replay_execution is not None
                and self._provider_replay_execution.session_id == session_id
                else None
            )
            # The pipeline's own injection was disabled at admission. Turning
            # off polishing later must still deliver this session's raw text.
            polishing_session = bool(session_id and session_id in self._post_processing_session_ids)
            post_processing_requested = polishing_session and _wa().Config.POST_PROCESSING_ENABLED
            pipeline_audio_diagnostics = (
                pipeline.audio_diagnostics()
                if pipeline and callable(getattr(pipeline, "audio_diagnostics", None))
                else None
            )
            audible_audio_observed = self._hot_path_has_mark(session_id, "first_audible_audio_frame")
            quiet_recording = (
                _wa()._audio_diagnostics_indicate_silence(pipeline_audio_diagnostics) and not audible_audio_observed
            )
            async_finalization = _wa()._live_pipeline_uses_async_finalization(pipeline)
            stop_timeout_secs = self._live_mic_stop_timeout_seconds(
                current=current,
                async_finalization=async_finalization,
                quiet_recording=quiet_recording,
                service_name=str(getattr(pipeline, "service_name", "") or ""),
                local_model=getattr(pipeline, "onnx_model_name", None),
            )
            is_realtime_service = (
                pipeline
                and pipeline.service_name == "soniox"
                and (
                    _wa().Config.SONIOX_MODE == "realtime"
                    or (provider_replay_execution is not None and provider_replay_execution.provider == "soniox")
                )
                and not post_processing_requested
            )
            current_has_text = bool(current and current.content_text().strip())
            silent_early_exit = bool(
                pipeline
                and _wa()._audio_diagnostics_have_pipecat_vad_silence(pipeline_audio_diagnostics)
                and not audible_audio_observed
                and not is_realtime_service
                and not current_has_text
                and callable(getattr(pipeline, "cancel_silent_recording", None))
            )
            self._live_transcribing_visible = bool(not is_realtime_service and not silent_early_exit)
            self._set_recording_state(RecordingState.FINALIZING, context="stop_listening")
            self._emit_workflow_event(
                message="Live mic stop requested",
                event="api.session.stop_requested",
                workflow="live_mic",
                stage="session_stop",
                session_id=session_id,
                record=current,
                provider=provider_used,
                milestone=True,
                outcome="started",
                meta={
                    "async_finalization": async_finalization,
                    "quiet_recording": quiet_recording,
                    "audible_audio_observed": audible_audio_observed,
                    "stop_timeout_seconds": stop_timeout_secs,
                    "post_processing": post_processing_requested,
                    "audio": {
                        "sampleCount": (pipeline_audio_diagnostics or {}).get("audioLevelSampleCount")
                        if isinstance(pipeline_audio_diagnostics, dict)
                        else None,
                        "maxObservedRms": (pipeline_audio_diagnostics or {}).get("maxObservedRms")
                        if isinstance(pipeline_audio_diagnostics, dict)
                        else None,
                        "speechObserved": (pipeline_audio_diagnostics or {}).get("speechObserved")
                        if isinstance(pipeline_audio_diagnostics, dict)
                        else None,
                    },
                },
            )

            # Clear pipeline references immediately to prevent double-stop
            # NOTE: We do NOT clear _current here - it must remain set until
            # pipeline.stop() completes so the transcription callback can still
            # append text to it (especially for async STT like Soniox async)
            self._pipeline = None
            self._pipeline_task = None

        # Now do the actual stopping work (outside the lock to not block hotkey checks)
        # But we've already cleared _is_listening so no new start will happen

        stop_status = None
        if is_realtime_service:
            # Realtime finals can be handed off as soon as the stop begins.
            self._overlay_audio_enabled = False
            self._hide_recording_overlay_async(session_id=session_id)
        elif silent_early_exit:
            self._overlay_audio_enabled = False
            self._hide_recording_overlay_async(session_id=session_id)
            stop_status = status_event("No speech detected", False, session_id=session_id)
            self._emit_workflow_event(
                message="Live mic silent recording skipped provider finalization",
                event="api.session.silent_skipped_provider",
                workflow="live_mic",
                stage="session_stop",
                session_id=session_id,
                record=current,
                provider=provider_used,
                milestone=True,
                outcome="success",
                meta={
                    "audio": {
                        "sampleCount": (pipeline_audio_diagnostics or {}).get("audioLevelSampleCount")
                        if isinstance(pipeline_audio_diagnostics, dict)
                        else None,
                        "maxObservedRms": (pipeline_audio_diagnostics or {}).get("maxObservedRms")
                        if isinstance(pipeline_audio_diagnostics, dict)
                        else None,
                        "pipecatVad": (pipeline_audio_diagnostics or {}).get("pipecatVad")
                        if isinstance(pipeline_audio_diagnostics, dict)
                        else None,
                    }
                },
            )
        else:
            # Show transcribing state for async services that need processing time
            self._overlay_audio_enabled = False
            self._show_transcribing_overlay_async(session_id=session_id)
            stop_status = transcribing_event(session_id=session_id)
            if provider_replay_execution is not None:
                await self.broadcast(stop_status)
                stop_status = None
                provider_replay_execution.marker("recording_state_transcribing_emitted")
                # The private installed App-UX replay must keep this real
                # frontend state observable for two independent UIA traversals.
                # The measured interval ends at the visible frame, so this
                # post-marker hold cannot improve the measured latency.
                if provider_replay_execution.manual_stop_required:
                    await asyncio.sleep(PROVIDER_REPLAY_MANUAL_STOP_VISIBLE_HOLD_SECONDS)

        stop_error: Exception | None = None
        stop_error_info: ProviderUserError | None = None
        slow_runner: asyncio.Task | None = None
        pipeline_stop_completed = pipeline is None
        retrigger_hotkey_toggle = False
        try:
            async with self._concurrent_stop_status(stop_status):
                if pipeline:
                    if (
                        provider_used == "azure_mai"
                        and post_processing_requested
                        and not silent_early_exit
                        and provider_replay_execution is None
                    ):
                        try:
                            self._refresh_live_polishing_connection()
                        except Exception as exc:
                            # An optional connection hint must never prevent capture shutdown.
                            _wa().logger.debug("Skipping live polishing TLS refresh: {}", type(exc).__name__)
                    try:
                        await self._stop_live_pipeline(
                            pipeline, silent=silent_early_exit, timeout_secs=stop_timeout_secs
                        )
                        pipeline_stop_completed = True
                    except Exception as exc:
                        if not silent_early_exit and quiet_recording and _wa()._pipeline_stop_timeout_error(exc):
                            _wa().logger.info(
                                "Suppressing async live transcription timeout after quiet recording "
                                f"(timeout={stop_timeout_secs:g}s, provider={provider_used})"
                            )
                        else:
                            raise
                    if not silent_early_exit:
                        if provider_replay_execution is not None:
                            capture_snapshot = getattr(
                                pipeline,
                                "provider_replay_capture_attestation",
                                None,
                            )
                            provider_replay_execution.attach_capture_attestation(
                                capture_snapshot() if callable(capture_snapshot) else None
                            )
                        self._record_provider_success(provider_used or "")

                # Now that pipeline has stopped and transcription callback has fired,
                # clear _current to prevent any further modifications
                with self._current_lock:
                    if self._current and (session_id is None or self._current.id == session_id):
                        self._current = None

                # Hide overlay for async services after processing completes
                if not is_realtime_service and not post_processing_requested and self._session_id == session_id:
                    self._overlay_audio_enabled = False
                    self._hide_recording_overlay_async(session_id=session_id)

                predecessor = self._live_mic_injection_predecessors.get(session_id or "")
                deferred_output = polishing_session or predecessor is not None
                if pipeline_task:
                    pipeline_task.cancel()
                    if deferred_output and current and not silent_early_exit:
                        # The runner can emit a final in its cancellation cleanup.
                        # Never polish or paste a snapshot that it can still change.
                        done, _ = await asyncio.wait((pipeline_task,), timeout=_LIVE_MIC_RUNNER_DRAIN_SECONDS)
                        if not done:
                            slow_runner = pipeline_task
                            raise TimeoutError("Live microphone output did not finish in time")
                    with contextlib.suppress(asyncio.CancelledError):
                        await pipeline_task

                # Overlap only a pair. Direct providers share failure circuits
                # and the local model has one inference slot.
                if predecessor is not None and not (
                    post_processing_requested
                    and provider_replay_execution is None
                    and len(self._live_mic_insertion_done) <= 2
                    and self._uses_openrouter_live_polishing()
                ):
                    await asyncio.shield(predecessor)
                if (
                    post_processing_requested
                    and _wa().Config.POST_PROCESSING_ENABLED
                    and current
                    and not silent_early_exit
                ):
                    await self._post_process_and_inject_live_transcript(
                        current,
                        session_id=session_id,
                        provider=provider_used,
                        provider_replay_execution=provider_replay_execution,
                        insertion=insertion,
                    )
                elif deferred_output and current and not silent_early_exit:
                    await self._inject_live_transcript_text(
                        current.content_text(),
                        record=current,
                        session_id=session_id,
                        provider=provider_used,
                        post_processed=False,
                        insertion=insertion,
                    )
                # The provider stream and pipeline task are closed, and raw or
                # polished output is fully inserted. DB/UI cleanup must not hold
                # ready successors. Per-chunk paste callbacks never release this.
                if session_id is not None:
                    self._complete_live_mic_insertion(session_id=session_id)
        except Exception as exc:
            stop_error = exc
            stop_error_info = self._provider_user_error(exc, provider=provider_used)
            if slow_runner is None:
                self._record_live_mic_provider_failure(session_id, provider_used or "", exc)
            _wa().logger.exception("Error while stopping live pipeline")
            category = stop_error_info.category
            user_msg = stop_error_info.message
            self._emit_workflow_event(
                message=f"Live mic stop failed: {user_msg}",
                event="api.session.failed",
                workflow="live_mic",
                stage="session_stop",
                level="ERROR",
                session_id=session_id,
                record=current,
                provider=provider_used,
                milestone=True,
                outcome="failure",
                error_category=category.value,
                meta={
                    "error_type": type(exc).__name__,
                    "provider_error_code": stop_error_info.code,
                },
            )
            if self._session_id == session_id:
                self._overlay_audio_enabled = False
                self._notify_live_mic_failure_async(
                    session_id=session_id,
                    error_category=category.value,
                )
            error_payload = self._provider_error_event(exc, provider=provider_used, session_id=session_id)
            await self.broadcast(error_payload)
        finally:
            # A cancelled polishing task still owns its overlay until a new
            # session starts. Keep the failure notification if one was shown.
            if (
                post_processing_requested
                and not stop_error
                and not silent_early_exit
                and self._session_id == session_id
            ):
                self._overlay_audio_enabled = False
                self._hide_recording_overlay_async(session_id=session_id)
            # Do not advertise an idle controller while its prior persisted
            # lease is still active. Otherwise a queued toggle can construct a
            # new pipeline and then collide with this controller's old session.
            try:
                native_audio_stop_confirmation = _wa()._pipeline_native_audio_stop_confirmation(
                    pipeline,
                    pipeline_stop_completed=pipeline_stop_completed,
                )
                cleanup_confirmed = await self._confirm_live_mic_capture_cleanup(
                    session_id=session_id,
                    claim=audio_claim,
                    pipeline=pipeline,
                    native_stopped=native_audio_stop_confirmation,
                )
                if audio_claim is not None and cleanup_confirmed is True:
                    await _wa()._release_persistent_audio(self, audio_claim)
                elif audio_claim is not None and cleanup_confirmed is False:
                    _wa().logger.error(
                        "Persistent native-audio admission retained after unconfirmed native Live Mic stop"
                    )
                    if native_audio_stop_confirmation is True and stop_error is None:
                        stop_error_info = _wa()._live_mic_admission_conflict_info(self, audio_claim)
                        stop_error = RuntimeError(stop_error_info.code)
            except Exception as release_exc:
                _wa().logger.warning(
                    "Persistent native-audio admission release after stop failed: {}",
                    type(release_exc).__name__,
                )
            async with self._listening_lock:
                if getattr(self, "_live_mic_stop_owner", None) is stop_owner:
                    self._live_mic_stop_owner = None
                    self._is_stopping = False
                if session_id is None or self._session_id == session_id:
                    self._live_transcribing_visible = False
                    self._clear_input_warning_state(session_id=session_id, broadcast=True)
                    self._set_status("Error" if stop_error else "Stopped", session_id=session_id)
                    self._session_id = None
                    self._active_provider = None
                    if stop_error:
                        self._set_recording_state(RecordingState.FAILED, context="stop_listening")
                    else:
                        self._set_recording_state(RecordingState.COMPLETED, context="stop_listening")
                    self._set_recording_state(RecordingState.IDLE, context="stop_listening")
                    if self._pending_hotkey_toggle:
                        if stop_error:
                            self._cancel_pending_live_mic_start()
                        else:
                            retrigger_hotkey_toggle = True
                if session_id:
                    recorded = getattr(self, "_live_mic_provider_failure_recorded", None)
                    if isinstance(recorded, set):
                        recorded.discard(session_id)

            if current:
                current.finish("failed" if stop_error else "completed")
                if stop_error:
                    info = stop_error_info or self._provider_user_error(stop_error, provider=provider_used)
                    # Failure details belong to the durable status, never the
                    # words that are counted, copied, summarized, or exported.
                    current.step = info.message
                self._add_to_history(current)
                retained_length = len(current.content_text()) if slow_runner is not None else 0
                await self._save_transcript_to_db_async(current)
                if slow_runner is not None:
                    self._retain_slow_runner_finals(stop_owner, slow_runner, current, retained_length, insertion)
                finished_payload = session_finished_event(
                    current.to_public(include_content=True),
                    session_id=session_id,
                )
                await self.broadcast(finished_payload)
                if slow_runner is None or retained_length:
                    await self._report_skipped_dictation_insertion(current, insertion)
                if provider_replay_execution is not None:
                    try:
                        provider_replay_execution.marker("session_finished_emitted")
                    except ProviderReplayError:
                        provider_replay_execution.fail("pipeline_failed")
                await self._broadcast_history_updated(record=current, reason="session_finished")
                duration_ms = None
                if current._started_at_monotonic is not None:
                    duration_ms = (_wa().time.monotonic() - current._started_at_monotonic) * 1000
                self._emit_workflow_event(
                    message="Live mic session completed" if not stop_error else "Live mic session failed",
                    event="api.session.completed" if not stop_error else "api.session.failed",
                    workflow="live_mic",
                    stage="session_done",
                    level="INFO" if not stop_error else "ERROR",
                    session_id=session_id,
                    record=current,
                    provider=provider_used,
                    milestone=True,
                    duration_ms=duration_ms,
                    outcome="success" if not stop_error else "failure",
                    error_category=(
                        stop_error_info or self._provider_user_error(stop_error, provider=provider_used)
                    ).category.value
                    if stop_error
                    else None,
                )
            self._mark_hot_path(session_id, "session_finished")
            self._emit_hot_path_report_once(session_id, required_marker=None)
            self._clear_hot_path_tracer(session_id)
            # A release during persistence can revoke a queued press. Never
            # substitute a fresh start without its gesture and destination.
            retrigger_hotkey_toggle = retrigger_hotkey_toggle and self._pending_live_mic_start is not None
            if (
                not retrigger_hotkey_toggle
                and not self._is_listening
                and not self._is_stopping
                and not self._shutting_down
                and _wa()._audio_admission_owner(self).current is None
            ):
                self._resume_idle_mic_prewarm_after_capture()
            if session_id:
                self._post_processing_session_ids.discard(session_id)
            if provider_replay_execution is not None:
                if stop_error is not None:
                    provider_replay_execution.fail("provider_failed")
                await provider_replay_execution.close()
                if self._provider_replay_execution is provider_replay_execution:
                    self._provider_replay_execution = None
        if retrigger_hotkey_toggle:
            _wa().logger.info("Applying deferred hotkey event after stop completed.")
            self._spawn_detached(self._start_pending_live_mic(), name="live_mic_continuation_start")
        return stop_error_info

    def _dispatch_hotkey_toggle(self) -> None:
        now = _wa().time.monotonic()
        if now - self._last_hotkey_dispatch_at < self._hotkey_dispatch_debounce_seconds:
            return
        self._last_hotkey_dispatch_at = now
        try:
            target = capture_dictation_target()
            self._spawn_detached_threadsafe(
                lambda: self._handle_hotkey_toggle(target),
                name="hotkey_toggle",
            )
        except Exception as exc:
            _wa().logger.error(f"Failed to dispatch hotkey event: {exc}")

    def _dispatch_post_processing_hotkey_toggle(self) -> None:
        now = _wa().time.monotonic()
        if now - self._last_hotkey_dispatch_at < self._hotkey_dispatch_debounce_seconds:
            return
        self._last_hotkey_dispatch_at = now
        try:
            target = capture_dictation_target()
            self._spawn_detached_threadsafe(
                lambda: self._handle_post_processing_hotkey_toggle(target),
                name="post_processing_hotkey_toggle",
            )
        except Exception as exc:
            _wa().logger.error(f"Failed to dispatch post-processing hotkey event: {exc}")

    async def _toggle_hotkey_poll_loop(self) -> None:
        """
        Polling fallback for toggle mode.

        Some keyboard-hook setups occasionally miss add_hotkey callbacks after long runtimes.
        We keep a lightweight edge-triggered poller as a reliability backstop.
        """
        last_pressed = False
        while True:
            try:
                kb = self._keyboard
                is_pressed = bool(kb.is_pressed(_wa().Config.HOTKEY)) if kb and hasattr(kb, "is_pressed") else False
                if is_pressed and not last_pressed:
                    self._dispatch_hotkey_toggle()
                last_pressed = is_pressed
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                now = _wa().time.monotonic()
                if now - self._last_toggle_poll_error_log >= 5.0:
                    self._last_toggle_poll_error_log = now
                    _wa().logger.warning(f"Toggle-hotkey polling error for '{_wa().Config.HOTKEY}': {exc}")
            await asyncio.sleep(0.05)

    async def _handle_hotkey_toggle(self, target: DictationTarget | None = None) -> None:
        await self._handle_dictation_hotkey(target, post_process=False)

    async def _handle_post_processing_hotkey_toggle(self, target: DictationTarget | None = None) -> None:
        await self._handle_dictation_hotkey(target, post_process=True)

    async def _handle_dictation_hotkey(self, target: DictationTarget | None, *, post_process: bool) -> None:
        if self._pending_live_mic_start is not None:
            self._revoke_live_mic_starts()
            return
        if self._live_mic_start_in_progress_generation is not None:
            if self._should_ignore_duplicate_start_toggle():
                return
            self.request_background_stop_listening(dictation_target=target)
            return
        if self._is_stopping:
            self._queue_live_mic_start(post_process=post_process, dictation_target=target)
            return
        if self._is_listening:
            if self._should_ignore_duplicate_start_toggle():
                return
            self.request_background_stop_listening(dictation_target=target)
            return
        await self.start_listening(post_process=post_process, dictation_target=target)

    def register_hotkeys(self) -> None:
        if _wa().os.getenv(_wa()._DISABLE_HOTKEYS_ENV, "").strip().lower() in {"1", "true", "yes"}:
            _wa().logger.info("Hotkeys disabled via SCRIBER_DISABLE_HOTKEYS")
            return
        if _wa().os.getenv(_wa()._RUNTIME_MODE_ENV, "").strip().lower() == "tauri-supervised" and _wa().os.getenv(
            "SCRIBER_ENABLE_PYTHON_HOTKEYS_IN_TAURI", ""
        ).strip().lower() not in {"1", "true", "yes", "on"}:
            _wa().logger.info("Python hotkeys skipped in Tauri-supervised runtime; Rust owns global hotkeys")
            return
        try:
            import keyboard as kb  # type: ignore
        except Exception as exc:  # pragma: no cover - platform/env dependent
            _wa().logger.warning(f"Hotkeys disabled (keyboard module missing or headless env): {exc}")
            return

        self._keyboard = kb

        # Some keyboard builds lack internal hotkey sets; create stubs to avoid attribute errors.
        try:
            listener = getattr(kb, "_listener", None)
            if listener:
                if not hasattr(listener, "blocking_hotkeys"):
                    listener.blocking_hotkeys = set()
                if not hasattr(listener, "nonblocking_hotkeys"):
                    listener.nonblocking_hotkeys = set()
                if not hasattr(listener, "nonblocking_keys_pressed"):
                    listener.nonblocking_keys_pressed = set()
        except Exception:
            _wa().logger.warning("Keyboard listener is missing; hotkeys may be unavailable.")
            return

        if not hasattr(kb, "add_hotkey") or not hasattr(kb, "clear_all_hotkeys"):
            _wa().logger.warning("Keyboard hotkey methods unavailable; skipping hotkey registration.")
            return

        if self._ptt_task:
            # Saving another shortcut must not split a held dictation.
            if (
                _wa().Config.MODE == "push_to_talk"
                and self._ptt_hotkey == _wa().Config.HOTKEY
                and not self._ptt_task.done()
                and not self._ptt_task.cancelling()
            ):
                return
            self._ptt_task.cancel()
            self._ptt_task = None
        if self._toggle_hotkey_poll_task:
            self._toggle_hotkey_poll_task.cancel()
            self._toggle_hotkey_poll_task = None
        self._pending_hotkey_toggle = False
        self._last_hotkey_dispatch_at = 0.0

        try:
            kb.clear_all_hotkeys()
            if _wa().Config.MODE == "push_to_talk":
                self._ptt_hotkey = _wa().Config.HOTKEY
                self._ptt_task = asyncio.create_task(self._ptt_loop(self._ptt_hotkey), name="ptt_loop")
                _wa().logger.info(f"Push-to-Talk active: {_wa().Config.HOTKEY}")
            else:
                kb.add_hotkey(
                    _wa().Config.HOTKEY,
                    self._dispatch_hotkey_toggle,
                )
                post_processing_hotkey_enabled = (
                    _wa().Config.POST_PROCESSING_ENABLED
                    and bool(_wa().Config.POST_PROCESSING_HOTKEY)
                    and _wa().Config.POST_PROCESSING_HOTKEY != _wa().Config.HOTKEY
                )
                if post_processing_hotkey_enabled:
                    kb.add_hotkey(
                        _wa().Config.POST_PROCESSING_HOTKEY,
                        self._dispatch_post_processing_hotkey_toggle,
                    )
                self._toggle_hotkey_poll_task = asyncio.create_task(
                    self._toggle_hotkey_poll_loop(),
                    name="toggle_hotkey_poll",
                )
                _wa().logger.info(f"Hotkey registered: {_wa().Config.HOTKEY} (Toggle)")
                if post_processing_hotkey_enabled:
                    _wa().logger.info(
                        f"Post-processing hotkey registered: {_wa().Config.POST_PROCESSING_HOTKEY} (Toggle)"
                    )
                _wa().logger.debug(f"Toggle hotkey polling fallback active: {_wa().Config.HOTKEY}")
        except Exception as exc:
            _wa().logger.error(f"Failed to register hotkey: {exc}")

    async def _ptt_loop(self, hotkey: str | None = None) -> None:
        hotkey = hotkey or _wa().Config.HOTKEY
        is_pressed = False
        press: PushToTalkCommand | None = None
        session_id: str | None = None

        def release(*, physical: bool) -> asyncio.Task | None:
            nonlocal press
            owner, press = press, None
            # The UI or another gesture may have taken over while we waited.
            if owner is None or self._push_to_talk_owner is not owner:
                return None
            if session_id is not None and session_id != self._session_id:
                self._push_to_talk_owner = None
                return None
            # A queued start may publish its session only after our start returned.
            self.request_live_mic_stop(
                PushToTalkCommand(owner.gesture_id, self._push_to_talk_revision + 1),
                expected_session_id=self._session_id if self._is_listening else None,
                dictation_target=capture_dictation_target() if physical else None,
            )
            return self._background_stop_task

        try:
            while True:
                try:
                    kb = self._keyboard
                    was_pressed = is_pressed
                    is_pressed = kb.is_pressed(hotkey) if kb else False
                    if is_pressed and not was_pressed and self._push_to_talk_owner is None:
                        marker = PushToTalkCommand(str(uuid4()), self._push_to_talk_revision + 1)
                        if self._accept_push_to_talk_start(marker):
                            press = marker
                            session_id = None
                            await self.start_listening(push_to_talk=marker, dictation_target=capture_dictation_target())
                            if self._is_listening and self._push_to_talk_owner is marker:
                                session_id = self._session_id
                    elif not is_pressed and was_pressed:
                        # The controller owns finalization even if this poller is replaced.
                        stop_task = release(physical=True)
                        if stop_task is not None:
                            await asyncio.shield(stop_task)
                except Exception as exc:
                    now = _wa().time.monotonic()
                    if now - self._last_ptt_error_log >= 5.0:
                        self._last_ptt_error_log = now
                        _wa().logger.warning(f"Push-to-Talk polling error for '{hotkey}': {exc}")
                await asyncio.sleep(0.05)
        finally:
            # Rebinding removes the only observer of the old key's release.
            # A synthetic release cannot choose a new foreground destination.
            release(physical=False)
