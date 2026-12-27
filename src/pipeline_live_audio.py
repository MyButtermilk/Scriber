"""Live-audio stop, drain, prewarm handoff, and diagnostics mixin for ScriberPipeline."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import sys
import time
from typing import TYPE_CHECKING, Any

from loguru import logger
from pipecat.frames.frames import EndFrame, VADUserStoppedSpeakingFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_service import SegmentedSTTService

from src.config import Config
from src.core.error_diagnostics import exception_diagnostics
from src.mic_silence_stop import MicSilenceStopObserver
from src.pipeline_analyzers import (
    LIVE_STT_STOP_VAD_FLUSH_BEFORE_END,
    _create_vad_analyzer,
    _live_service_needs_local_vad,
    _live_stt_stop_strategy,
)
from src.pipeline_processors import (
    SegmentedSTTRecordingGate,
    _provider_commit_results,
    _ProviderCommitResults,
    _ProviderIngressDrainFrame,
)
from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.env_values import env_float

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable


_UNANSWERED_COMMIT_GRACE_SECONDS = 0.5


def _pipeline_mod() -> Any:
    return sys.modules.get("src.pipeline")


class _ScriberPipelineLiveAudioMixin:
    """Live audio stop/drain, prewarm handoff, and capture diagnostics methods."""

    if TYPE_CHECKING:
        service_name: str
        audio_input: Any
        pipeline: Any
        task: Any
        runner: Any
        is_active: bool
        mic_prewarm_manager: Any
        on_status_change: Callable[[str], Any] | None
        on_capture_stopped: Callable[[], Awaitable[None]] | None
        on_silence_timeout: Callable[[], Any] | None
        _final_transcription_generation: int
        _last_final_transcription_at: float
        _final_transcription_received: asyncio.Event
        _mic_prewarm_handoff_prepared: bool
        _mic_prewarm_handoff_resumed: bool
        _audio_cleanup_lock: asyncio.Lock
        _provider_ingress_drain_processor: Any
        _capture_stop_failed: bool
        _capture_stop_drained: bool
        _capture_stopped_notified: bool
        _native_audio_stop_confirmation: bool | None
        _provider_replay_capture_attestation: dict[str, Any] | None
        _terminal_error: str
        _last_error_diagnostics: dict[str, Any]
        _silence_stop_observer: Any
        _vad_observer: Any
        _start_done: asyncio.Event

        def _record_terminal_error(self, message: str) -> None: ...
        def last_error_diagnostics(self) -> dict[str, Any]: ...

    @staticmethod
    def _soniox_realtime_stop_final_timeout_seconds() -> float:
        raw = os.getenv("SCRIBER_SONIOX_RT_STOP_FINAL_TIMEOUT_SECONDS", "3.0")
        try:
            value = float(raw)
        except TypeError, ValueError:
            value = 3.0
        return min(10.0, max(0.25, value))

    async def _wait_for_soniox_manual_finalize(
        self,
        service: Any,
        receive_task: asyncio.Task | None,
        *,
        settled_before: int,
        timeout_seconds: float,
    ) -> str:
        """Wait for the answer to the stop's finalize request.

        A semantic endpoint of an earlier sentence can still be in flight at the
        stop. It produces a final too, but the last words are only in the answer
        to the request. The answer may also contain no text at all.
        """
        results = service.manual_finalize_results
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_seconds)
        while True:
            answered = results.settled > settled_before
            # The caller cancels the pipeline next, and a cancel overtakes finals
            # that are still queued between the service and the transcript.
            if answered and self._final_transcription_generation >= service.finals_pushed:
                return "final"
            if not answered and receive_task is not None and receive_task.done():
                if receive_task.cancelled():
                    return "cancelled"
                if (exc := receive_task.exception()) is not None:
                    logger.debug("Soniox receive task completed with error: {}", type(exc).__name__)
                    return "error"
                return "receive_done"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout"
            results._changed.clear()
            self._final_transcription_received.clear()
            signals = [
                asyncio.create_task(results._changed.wait()),
                asyncio.create_task(self._final_transcription_received.wait()),
            ]
            watched: list[asyncio.Task] = list(signals)
            if not answered and receive_task is not None:
                watched.append(receive_task)
            try:
                await asyncio.wait(watched, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for signal in signals:
                    signal.cancel()
                await asyncio.gather(*signals, return_exceptions=True)

    async def _prepare_mic_prewarm_for_capture_stop_locked(self) -> bool:
        """Start idle prewarm before the active WASAPI client is stopped.

        Segmented providers keep their downstream pipeline alive while a final
        HTTP request runs.  The microphone handoff must not wait for that
        provider work: starting the replacement client first keeps the Windows
        privacy indicator continuous.  The state flags make the later full
        audio cleanup idempotent while still allowing a failed start to retry.
        Callers must hold ``_audio_cleanup_lock`` so provider-failure cleanup
        cannot race a user-requested segmented stop.
        """
        manager = self.mic_prewarm_manager
        if manager is None:
            return False

        if not self._mic_prewarm_handoff_prepared:
            detach_active_capture = getattr(manager, "detach_active_capture", None)
            if callable(detach_active_capture):
                try:
                    await asyncio.to_thread(detach_active_capture, None)
                except Exception as exc:
                    logger.debug(f"Mic prewarm detach before audio cleanup warning: {exc}")
            self._mic_prewarm_handoff_prepared = True

        if not Config.MIC_ALWAYS_ON:
            return False
        if self._mic_prewarm_handoff_resumed:
            return True

        audio_input = self.audio_input
        external_handoff_prepared = False
        prepare_external_handoff = getattr(
            audio_input,
            "prepare_external_capture_handoff",
            None,
        )
        if callable(prepare_external_handoff):
            try:
                external_handoff_prepared = bool(prepare_external_handoff())
            except Exception as exc:
                logger.debug(f"Mic external handoff diagnostic preparation warning: {exc}")

        try:
            self._mic_prewarm_handoff_resumed = bool(await asyncio.to_thread(manager.resume_after_active_capture))
        except Exception as exc:
            logger.debug(f"Mic prewarm pre-resume before audio cleanup warning: {exc}")
            self._mic_prewarm_handoff_resumed = False
        if external_handoff_prepared:
            handoff_resolution = (
                "confirm_external_capture_handoff"
                if self._mic_prewarm_handoff_resumed
                else "cancel_external_capture_handoff"
            )
            resolve_external_handoff = getattr(
                audio_input,
                handoff_resolution,
                None,
            )
            if callable(resolve_external_handoff):
                try:
                    resolve_external_handoff()
                except Exception as exc:
                    logger.debug(f"Mic external handoff diagnostic resolution warning: {exc}")
        return self._mic_prewarm_handoff_resumed

    def _requires_provider_ingress_audio_drain(self) -> bool:
        mod = _pipeline_mod()
        services = getattr(mod, "_PROVIDER_INGRESS_DRAIN_SERVICES", frozenset())
        return str(self.service_name or "").strip().lower() in services

    async def _abort_before_provider_finalization(self, *, reason: str) -> None:
        """Cancel without allowing a buffered provider to upload partial PCM."""

        self._mark_provider_terminal_transcription_skip()

        task = self.task
        if task is not None and not task.has_finished():
            try:
                try:
                    cancellation = task.cancel(reason=reason)
                except TypeError:
                    cancellation = task.cancel()
                if inspect.isawaitable(cancellation):
                    await asyncio.wait_for(
                        cancellation,
                        timeout=getattr(_pipeline_mod(), "_PROVIDER_INGRESS_ABORT_TIMEOUT_SECONDS", 2.0),
                    )
            except TimeoutError:
                logger.debug("Timed out cancelling pipeline after audio drain failure")
            except Exception as exc:
                logger.debug(
                    "Pipeline cancel after audio drain failure warning: {}",
                    exc,
                )

        runner = self.runner
        cancel_runner = getattr(runner, "cancel", None)
        if callable(cancel_runner):
            try:
                cancellation = cancel_runner()
                if inspect.isawaitable(cancellation):
                    await asyncio.wait_for(
                        cancellation,
                        timeout=getattr(_pipeline_mod(), "_PROVIDER_INGRESS_ABORT_TIMEOUT_SECONDS", 2.0),
                    )
            except TimeoutError:
                logger.debug("Timed out cancelling runner after audio drain failure")
            except Exception as exc:
                logger.debug(
                    "Runner cancel after audio drain failure warning: {}",
                    exc,
                )

    async def _await_provider_ingress_audio_drain(self, audio_input: Any) -> bool:
        """Fence SystemFrame audio before terminal provider finalization.

        Pipecat processes ``InputAudioRawFrame`` (a SystemFrame) and ``EndFrame``
        (a ControlFrame) on independent tasks.  Waiting for the transport's
        audio queue proves only that frames were enqueued at the first
        downstream processor.  This private SystemFrame traverses the same
        ingress path and is acknowledged immediately after the STT processor,
        making all earlier audio visible to terminal-buffered providers before
        EndFrame.
        """

        if not self._requires_provider_ingress_audio_drain():
            return False

        # Without a PipelineWorker there is no SystemFrame lane, EndFrame, or
        # terminal provider upload to fence.  Once a task exists, a missing
        # barrier remains a fail-closed runtime error below.
        if self.task is None:
            return False

        drain_processor = self._provider_ingress_drain_processor
        push_frame = getattr(audio_input, "push_frame", None)
        if drain_processor is None or not callable(push_frame):
            reason = "Provider ingress audio drain barrier is unavailable."
        else:
            frame = _ProviderIngressDrainFrame()
            try:
                await push_frame(frame, FrameDirection.DOWNSTREAM)
                await asyncio.wait_for(
                    frame.wait(),
                    timeout=getattr(_pipeline_mod(), "_PROVIDER_INGRESS_DRAIN_TIMEOUT_SECONDS", 2.0),
                )
                return True
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                reason = "Provider ingress audio drain barrier timed out before terminal transcription."
            except Exception as exc:
                logger.debug(
                    "Provider ingress audio drain barrier warning: {}",
                    exc,
                )
                reason = "Provider ingress audio drain barrier failed before terminal transcription."

        logger.error(reason)
        self._record_terminal_error(reason)
        await self._abort_before_provider_finalization(reason="provider ingress audio drain failed")
        raise RuntimeError(reason)

    def _record_capture_stop_failure(self, error: Exception) -> None:
        self._capture_stop_failed = True
        self._record_terminal_error("Microphone audio capture did not finish cleanly.")
        self._last_error_diagnostics.update(exception_diagnostics(error))

    async def _abort_if_capture_stop_failed(self) -> None:
        if not self._capture_stop_failed:
            return
        # Native release and complete audio delivery are separate outcomes.
        # Even a reaped producer must not turn truncated PCM into a successful
        # transcript; an unconfirmed producer remains available for stop retry.
        await self._abort_before_provider_finalization(reason="microphone capture did not drain")
        await self._cleanup_audio_input()
        self.is_active = False
        if self.on_status_change:
            self.on_status_change("Error")
        raise RuntimeError(self._terminal_error)

    @staticmethod
    def _read_native_audio_stop_confirmation(
        audio_input: Any,
        *,
        stop_call_completed: bool,
    ) -> bool | None:
        confirmation = getattr(audio_input, "native_audio_stop_confirmed", None)
        if not callable(confirmation):
            # Compatibility for non-native test/file transports: a completed
            # stop call is the strongest result their older boundary exposes.
            return True if stop_call_completed else None
        try:
            result = confirmation()
        except Exception:
            return None
        return result if result is True or result is False else None

    def native_audio_stop_confirmed(self) -> bool | None:
        """Return whether this pipeline has released its native producer."""

        confirmation = self._native_audio_stop_confirmation
        if confirmation is not None:
            return confirmation
        audio_input = self.audio_input
        if audio_input is None:
            return None
        return self._read_native_audio_stop_confirmation(
            audio_input,
            stop_call_completed=False,
        )

    async def _notify_capture_stopped(self) -> None:
        """Hand confirmed capture release to the controller before provider work."""
        if (
            self._capture_stopped_notified
            or self.on_capture_stopped is None
            or not self._capture_stop_drained
            or self.native_audio_stop_confirmed() is not True
        ):
            return
        self._capture_stopped_notified = True
        # A new capture can begin as soon as the controller callback returns.
        # The old provider's later cleanup must never detach/resume that new
        # session through the shared idle-prewarm manager.
        self.mic_prewarm_manager = None
        await self.on_capture_stopped()

    @contextlib.asynccontextmanager
    async def _release_capture_during_finalization(self, *, overlap: bool) -> AsyncIterator[None]:
        """Join the controller's SQLite release before stop can settle or retry."""
        if not overlap or self.on_capture_stopped is None:
            await self._notify_capture_stopped()
            yield
            return

        # Retire this session's prewarm reference before any provider teardown.
        # Only the controller may admit a successor, after the write commits.
        release = asyncio.create_task(self._notify_capture_stopped(), name="live-mic-capture-release", eager_start=True)
        if release.done():
            release.result()
            yield
            return
        try:
            yield
        finally:
            _, pending_cancel = await await_with_delayed_cancellation(release)
            if pending_cancel is not None:
                raise pending_cancel

    def _create_silence_stop_observer(self) -> MicSilenceStopObserver | None:
        if not Config.MIC_AUTO_STOP_ENABLED or self.on_silence_timeout is None:
            return None
        # This independent analyzer only observes speech; it never emits
        # provider turn boundaries, including on native streaming routes.
        mod = _pipeline_mod()
        create_vad = getattr(mod, "_create_vad_analyzer", _create_vad_analyzer)
        observer_cls = getattr(mod, "MicSilenceStopObserver", MicSilenceStopObserver)
        analyzer = create_vad(quiet_mic=True)
        if analyzer is None:
            logger.warning("Microphone silence stop is unavailable because Silero VAD is unavailable")
            return None
        return observer_cls(
            analyzer=analyzer,
            silence_seconds=Config.MIC_AUTO_STOP_SILENCE_SECONDS,
            on_timeout=self.on_silence_timeout,
        )

    async def _cleanup_audio_input(self) -> None:
        if self._silence_stop_observer is not None:
            self._silence_stop_observer.disarm()
        audio_input = self.audio_input
        if not audio_input:
            return
        has_prewarm_manager = self.mic_prewarm_manager is not None
        resume_prewarm = has_prewarm_manager and Config.MIC_ALWAYS_ON
        prewarm_resumed_before_stop = self._mic_prewarm_handoff_resumed
        async with self._audio_cleanup_lock:
            audio_input = self.audio_input
            if not audio_input:
                return
            supports_demote = getattr(audio_input, "supports_in_place_prewarm_demotion", None)
            use_in_place_demote = bool(
                resume_prewarm
                and not prewarm_resumed_before_stop
                and callable(supports_demote)
                and supports_demote()
                and callable(getattr(self.mic_prewarm_manager, "adopt_demoted_prewarm", None))
            )
            if has_prewarm_manager and not use_in_place_demote:
                prewarm_resumed_before_stop = bool(await self._prepare_mic_prewarm_for_capture_stop_locked())
            stop_call_completed = False
            try:
                # Pipeline instances are per-session, so keep_alive streams cannot
                # be safely reused here. Always close to avoid orphaned PortAudio
                # resources; a real always-on mic needs an app-level manager.
                if use_in_place_demote:
                    await audio_input.stop(EndFrame(), close_stream=True, demote_to_prewarm=True)
                else:
                    await audio_input.stop(EndFrame(), close_stream=True)
                stop_call_completed = True
                self._capture_stop_drained = True
            except Exception as exc:
                self._record_capture_stop_failure(exc)
                logger.debug(f"Audio input cleanup warning: {exc}")
            finally:
                if use_in_place_demote and self.mic_prewarm_manager is not None:
                    handoff_getter = getattr(audio_input, "demoted_prewarm_handoff", None)
                    demoted_id, demoted_payload = handoff_getter() if callable(handoff_getter) else ("", None)
                    if demoted_id:
                        prewarm_resumed_before_stop = bool(
                            self.mic_prewarm_manager.adopt_demoted_prewarm(
                                demoted_id,
                                payload=demoted_payload,
                            )
                        )
                    if not prewarm_resumed_before_stop:
                        detach_active_capture = getattr(self.mic_prewarm_manager, "detach_active_capture", None)
                        if callable(detach_active_capture):
                            with contextlib.suppress(Exception):
                                await asyncio.to_thread(detach_active_capture, None)
                self._native_audio_stop_confirmation = self._read_native_audio_stop_confirmation(
                    audio_input,
                    stop_call_completed=stop_call_completed,
                )
                if self._native_audio_stop_confirmation is not True:
                    self._record_capture_stop_failure(RuntimeError("microphoneNativeStopUnconfirmed"))
                capture_snapshot = getattr(
                    audio_input,
                    "provider_replay_capture_attestation",
                    None,
                )
                if callable(capture_snapshot):
                    try:
                        self._provider_replay_capture_attestation = capture_snapshot()
                    except Exception:
                        self._provider_replay_capture_attestation = None
                if self._terminal_error:
                    self.last_error_diagnostics()
                if self._native_audio_stop_confirmation is True:
                    self.audio_input = None
                self._mic_prewarm_handoff_prepared = False
                self._mic_prewarm_handoff_resumed = False
        if resume_prewarm and not prewarm_resumed_before_stop and self._native_audio_stop_confirmation is True:
            try:
                await asyncio.to_thread(self.mic_prewarm_manager.resume_after_active_capture)
            except Exception as exc:
                logger.debug(f"Mic prewarm resume after audio cleanup warning: {exc}")

    async def _stop_audio_capture_for_segmented_finalization(self) -> None:
        """Stop mic capture without ending the Pipecat pipeline.

        File/HTTP-style segmented STT providers finalize when they receive a
        UserStoppedSpeakingFrame. If we end the pipeline first, the downstream
        TextInjector can flush before the provider has emitted a final
        TranscriptionFrame. This helper stops the physical mic and drains queued
        audio frames while keeping the downstream pipeline open for finalization.
        """
        use_normal_cleanup = False
        async with self._audio_cleanup_lock:
            audio_input = self.audio_input
            if not audio_input:
                return
            supports_demote = getattr(audio_input, "supports_in_place_prewarm_demotion", None)
            use_in_place_demote = bool(
                Config.MIC_ALWAYS_ON
                and self.mic_prewarm_manager is not None
                and not self._mic_prewarm_handoff_resumed
                and callable(supports_demote)
                and supports_demote()
                and callable(getattr(self.mic_prewarm_manager, "adopt_demoted_prewarm", None))
            )
            prewarm_resumed = True if use_in_place_demote else await self._prepare_mic_prewarm_for_capture_stop_locked()
            if self.mic_prewarm_manager is not None and Config.MIC_ALWAYS_ON and not prewarm_resumed:
                # Do not create a deliberate privacy-indicator gap when the
                # overlap-first start fails. Release the lock before falling
                # back to normal cleanup, which retries before capture closes.
                use_normal_cleanup = True
            else:
                stop_call_completed = False
                stop_capture = getattr(
                    audio_input,
                    "stop_capture_for_finalization",
                    None,
                )
                if callable(stop_capture):
                    try:
                        if use_in_place_demote:
                            await stop_capture(close_stream=True, demote_to_prewarm=True)
                        else:
                            await stop_capture(close_stream=True)
                        stop_call_completed = True
                    except Exception as exc:
                        self._record_capture_stop_failure(exc)
                        logger.debug(f"Segmented STT capture-stop warning: {exc}")
                    finally:
                        if use_in_place_demote and self.mic_prewarm_manager is not None:
                            handoff_getter = getattr(audio_input, "demoted_prewarm_handoff", None)
                            demoted_id, demoted_payload = handoff_getter() if callable(handoff_getter) else ("", None)
                            if demoted_id and self.mic_prewarm_manager.adopt_demoted_prewarm(
                                demoted_id,
                                payload=demoted_payload,
                            ):
                                self._mic_prewarm_handoff_prepared = True
                                self._mic_prewarm_handoff_resumed = True
                            else:
                                detach_active_capture = getattr(self.mic_prewarm_manager, "detach_active_capture", None)
                                if callable(detach_active_capture):
                                    with contextlib.suppress(Exception):
                                        await asyncio.to_thread(detach_active_capture, None)
                                self._mic_prewarm_handoff_prepared = True
                                self._mic_prewarm_handoff_resumed = False
                        self._native_audio_stop_confirmation = self._read_native_audio_stop_confirmation(
                            audio_input,
                            stop_call_completed=stop_call_completed,
                        )
                        if self._native_audio_stop_confirmation is not True:
                            self._record_capture_stop_failure(RuntimeError("microphoneNativeStopUnconfirmed"))
                queue_drain_completed = False
                try:
                    audio_queue = getattr(audio_input, "_audio_in_queue", None)
                    if audio_queue is not None and callable(getattr(audio_queue, "join", None)):
                        await asyncio.wait_for(audio_queue.join(), timeout=1.0)
                    queue_drain_completed = True
                except TimeoutError:
                    self._record_capture_stop_failure(RuntimeError("microphoneDownstreamDrainTimeout"))
                    logger.debug("Timed out waiting for segmented STT audio queue to drain")
                except Exception as exc:
                    self._record_capture_stop_failure(exc)
                    logger.debug(f"Segmented STT audio queue drain warning: {exc}")
                if stop_call_completed and queue_drain_completed:
                    self._capture_stop_drained = True

        if use_normal_cleanup:
            logger.warning("Segmented STT prewarm handoff was not ready; using normal audio cleanup")
            await self._cleanup_audio_input()

    def _live_stt_final_failure_timeout_seconds(self) -> float:
        return env_float(
            "SCRIBER_LIVE_STT_FINAL_FAILURE_TIMEOUT_SECONDS",
            5.0,
            minimum=0.5,
            maximum=30.0,
        )

    async def _wait_for_new_final_transcription_or_done(
        self,
        *,
        after_generation: int,
        timeout_seconds: float,
        commit_results: _ProviderCommitResults | None = None,
        settled_before: int = 0,
    ) -> str:
        self._final_transcription_received.clear()
        if commit_results is not None:
            commit_results._changed.clear()
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + max(0.0, timeout_seconds)
        # A provider that counts its answers can still deliver the final of an
        # earlier phrase after the commit, so such a final must not end the wait
        # at once. It does after a short grace period, because Deepgram may send
        # no answer when nothing is left to finalize.
        final_counts_from = started + (_UNANSWERED_COMMIT_GRACE_SECONDS if commit_results is not None else 0.0)
        poll_seconds = 0.25
        while True:
            if commit_results is not None and commit_results.settled > settled_before:
                return "settled"
            if self._final_transcription_generation > after_generation and loop.time() >= final_counts_from:
                return "final"
            if self._terminal_error:
                return "error"
            if self.task and self.task.has_finished():
                return "finished"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout"
            wait_budget = min(poll_seconds, remaining)
            if self._final_transcription_generation > after_generation:
                wait_budget = min(wait_budget, max(0.0, final_counts_from - loop.time()))
            if commit_results is None:
                try:
                    await asyncio.wait_for(
                        self._final_transcription_received.wait(),
                        timeout=wait_budget,
                    )
                except TimeoutError:
                    continue
            else:
                final_wait = asyncio.create_task(self._final_transcription_received.wait())
                settled_wait = asyncio.create_task(commit_results._changed.wait())
                try:
                    done, _pending = await asyncio.wait(
                        (final_wait, settled_wait),
                        timeout=wait_budget,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for waiter in (final_wait, settled_wait):
                        if not waiter.done():
                            waiter.cancel()
                    await asyncio.gather(final_wait, settled_wait, return_exceptions=True)
                if not done:
                    continue
                if commit_results.settled > settled_before:
                    return "settled"
                commit_results._changed.clear()
            self._final_transcription_received.clear()

    async def _await_async_vad_commit_final(
        self,
        *,
        after_generation: int,
        final_response_pending: bool,
        commit_results: _ProviderCommitResults | None = None,
        settled_before: int = 0,
    ) -> str:
        if not final_response_pending or not self._uses_async_vad_commit_finalization():
            return "not_required"
        timeout_seconds = self._live_stt_final_failure_timeout_seconds()
        result = await self._wait_for_new_final_transcription_or_done(
            after_generation=after_generation,
            timeout_seconds=timeout_seconds,
            commit_results=commit_results,
            settled_before=settled_before,
        )
        if result == "final":
            logger.debug("Committed live STT final received; continuing immediately")
        elif result == "settled":
            # Silence, or speech the provider had already finalized (Deepgram
            # answers Finalize with an empty result then), is a valid answer.
            logger.debug("Committed live STT result answered without new text; continuing immediately")
        elif result == "timeout":
            message = (
                "The live transcription provider did not return its committed "
                f"final result within {timeout_seconds:g} seconds."
            )
            logger.warning(message)
            self._record_terminal_error(message)
        else:
            logger.debug(f"Committed live STT final wait ended without a final result ({result})")
        return result

    def audio_diagnostics(self) -> dict[str, Any] | None:
        audio_input = self.audio_input
        vad_snapshot = None
        if self._vad_observer is not None:
            try:
                vad_snapshot = self._vad_observer.snapshot()
            except Exception as exc:
                vad_snapshot = {"enabled": True, "available": False, "error": str(exc)}
        if not audio_input:
            if vad_snapshot is not None:
                return {"available": False, "pipecatVad": vad_snapshot}
            return None
        snapshot_fn = getattr(audio_input, "diagnostic_snapshot", None)
        if not callable(snapshot_fn):
            base_snapshot = {"available": False}
        else:
            try:
                base_snapshot = snapshot_fn()
            except Exception as exc:
                base_snapshot = {"available": False, "error": str(exc)}
        if vad_snapshot is not None:
            base_snapshot["pipecatVad"] = vad_snapshot
            if bool(vad_snapshot.get("speechObserved")):
                base_snapshot["speechObserved"] = True
                base_snapshot["speechObservedByVad"] = True
        return base_snapshot

    def provider_replay_capture_attestation(self) -> dict[str, Any] | None:
        """Return private replay evidence retained across audio cleanup."""

        snapshot = self._provider_replay_capture_attestation
        return dict(snapshot) if isinstance(snapshot, dict) else None

    def ensure_audio_health(
        self,
        *,
        reason: str = "watchdog",
        max_callback_gap_seconds: float | None = None,
    ) -> bool:
        audio_input = self.audio_input
        if not audio_input:
            return False
        ensure = getattr(audio_input, "ensure_stream_health", None)
        if not callable(ensure):
            return True
        return bool(
            ensure(
                reason=reason,
                max_callback_gap_seconds=max_callback_gap_seconds,
            )
        )

    def _stt_commit_results(self) -> _ProviderCommitResults | None:
        """Result counter of a realtime service that answers each commit once."""
        for processor in self._iter_pipeline_processors():
            if getattr(processor, "reports_provider_commit_results", False) or getattr(
                processor, "reports_commit_results", False
            ):
                return _provider_commit_results(processor)
        return None

    def _iter_pipeline_processors(self) -> list[Any]:
        pipeline = self.pipeline
        if not pipeline:
            return []
        processors: list[Any] = []
        seen: set[int] = set()
        for attr in ("processors", "steps", "_processors"):
            values = getattr(pipeline, attr, None)
            if not values:
                continue
            try:
                iterator = list(values)
            except TypeError:
                continue
            for processor in iterator:
                identity = id(processor)
                if identity not in seen:
                    seen.add(identity)
                    processors.append(processor)
        return processors

    def _adopt_capture_wav_artifact(self, artifact: Any) -> bool:
        """Transfer one Rust-owned WAV lease to the exact provider consumer."""

        for processor in self._iter_pipeline_processors():
            adopt = getattr(processor, "adopt_capture_wav_artifact", None)
            if not callable(adopt):
                continue
            try:
                if bool(adopt(artifact)):
                    return True
            except Exception as exc:
                logger.debug(f"Rust capture WAV provider handoff warning: {exc}")
        return False

    async def _flush_segmented_stt_buffers(self) -> bool:
        flushed = False
        for processor in self._iter_pipeline_processors():
            flush = getattr(processor, "flush_segment", None)
            if callable(flush):
                try:
                    flushed = bool(await flush(direction=FrameDirection.DOWNSTREAM)) or flushed
                except Exception as exc:
                    logger.debug(f"Segmented STT gate flush warning: {exc}")
        if flushed:
            return True

        if not self.pipeline:
            return False
        try:
            if any(isinstance(step, SegmentedSTTService) for step in self._iter_pipeline_processors()):
                logger.debug("Forcing segmented STT flush on stop")
                await self.pipeline.push_frame(
                    VADUserStoppedSpeakingFrame(),
                    direction=FrameDirection.DOWNSTREAM,
                )
                return True
        except Exception as exc:
            logger.debug(f"Segmented STT fallback flush warning: {exc}")
        return False

    async def _flush_live_vad_finalization_turn(self) -> bool:
        """Finalize a live streaming turn when the hotkey stops while speech is active."""
        if not self.pipeline or self._vad_observer is None or not _live_service_needs_local_vad(self.service_name):
            return False
        if self._requires_pre_endframe_stt_finalization():
            return False

        vad_snapshot = None
        if self._vad_observer is not None:
            try:
                vad_snapshot = self._vad_observer.snapshot()
            except Exception as exc:
                logger.debug(f"Live VAD finalization snapshot warning: {exc}")

        if vad_snapshot is not None:
            if not vad_snapshot.get("speechObserved"):
                return False
            if not vad_snapshot.get("speaking") and int(vad_snapshot.get("speechStoppedCount") or 0) > 0:
                return False

        try:
            logger.debug("Forcing live STT turn finalization on hotkey stop")
            await self.pipeline.push_frame(
                VADUserStoppedSpeakingFrame(),
                direction=FrameDirection.DOWNSTREAM,
            )
            return True
        except Exception as exc:
            logger.debug(f"Live STT finalization flush warning: {exc}")
            return False

    def _requires_pre_endframe_stt_finalization(self) -> bool:
        return any(
            isinstance(processor, SegmentedSTTService)
            or (
                isinstance(processor, SegmentedSTTRecordingGate)
                and processor.stop_strategy == LIVE_STT_STOP_VAD_FLUSH_BEFORE_END
            )
            for processor in self._iter_pipeline_processors()
        )

    def _uses_async_vad_commit_finalization(self) -> bool:
        if any(isinstance(processor, SegmentedSTTService) for processor in self._iter_pipeline_processors()):
            return False
        return _live_stt_stop_strategy(self.service_name) == LIVE_STT_STOP_VAD_FLUSH_BEFORE_END

    def _local_vad_final_response_pending(self) -> bool:
        observer = self._vad_observer
        if observer is None:
            return False
        try:
            snapshot = observer.snapshot()
        except Exception:
            return False
        if not snapshot.get("speechObserved"):
            return False
        if snapshot.get("speaking"):
            return True
        stopped_ago = snapshot.get("lastSpeechStoppedAgoSeconds")
        if stopped_ago is None:
            return False
        try:
            stopped_at = time.monotonic() - max(0.0, float(stopped_ago))
        except TypeError, ValueError:
            return False
        return self._last_final_transcription_at < stopped_at

    def _mark_provider_terminal_transcription_skip(self) -> None:
        for processor in self._iter_pipeline_processors():
            if hasattr(processor, "_buffer_size") or callable(getattr(processor, "_reset_buffer", None)):
                processor._skip_terminal_transcription = True

    async def cancel_silent_recording(self, timeout_secs: float = 5.0) -> None:
        """Cancel a live session without asking buffered async providers to transcribe silence."""
        logger.info("Cancelling silent live recording without provider finalization")
        self._mark_provider_terminal_transcription_skip()
        if self.on_status_change:
            self.on_status_change("No speech detected")

        await self._cleanup_audio_input()

        if self.task and not self.task.has_finished():
            try:
                try:
                    await self.task.cancel(reason="silent recording")
                except TypeError:
                    await self.task.cancel()
            except Exception as exc:
                logger.debug(f"Silent recording task cancel warning: {exc}")
        if self.runner:
            try:
                await self.runner.cancel()
            except Exception as exc:
                logger.debug(f"Silent recording runner cancel warning: {exc}")

        try:
            await asyncio.wait_for(self._start_done.wait(), timeout=timeout_secs)
        except TimeoutError:
            logger.debug("Timed out waiting for silent recording pipeline cancellation")
        self.is_active = False
