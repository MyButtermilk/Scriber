"""Live Mic can capture another thought while earlier text is finishing."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src import database, native_overlay, web_api
from src.api.live_mic_routes import LiveMicStartCommand, PushToTalkCommand, register_live_mic_routes
from src.gemini_realtime_stt import GeminiTranscribeLiveSTTService
from src.runtime.dictation_target import DictationTarget


class _ContinuationPipeline:
    """Separate physical capture and provider completion at the real boundary."""

    def __init__(self, *, injected: list[str], **kwargs):
        self.service_name = kwargs["service_name"]
        self.callbacks = kwargs
        self.text_injection_enabled = kwargs["text_injection_enabled"]
        self.injection_target_guard = kwargs["injection_target_guard"]
        self.injected = injected
        self.text = ""
        self.failure: Exception | None = None
        self.native_confirmation: bool | None = True
        self.native_stopped = False
        self.native_gate = asyncio.Event()
        self.native_gate.set()
        self.stop_started = asyncio.Event()
        self.capture_stopped = asyncio.Event()
        self.provider_gate = asyncio.Event()
        self.provider_completed = asyncio.Event()
        self.ready = asyncio.Event()
        self.finished = asyncio.Event()

    async def start(self):
        self.callbacks["on_mic_ready"]()
        self.callbacks["on_status_change"]("Listening")
        self.ready.set()
        await self.finished.wait()

    def native_audio_stop_confirmed(self):
        return self.native_confirmation if self.native_stopped else False

    def audio_diagnostics(self):
        return {"audioLevelSampleCount": 5, "maxObservedRms": 0.5, "speechObserved": True}

    async def stop(self, timeout_secs=None):
        self.stop_started.set()
        await self.native_gate.wait()
        self.native_stopped = True
        await self.callbacks["on_capture_stopped"]()
        self.capture_stopped.set()
        if self.provider_completed.is_set():
            if self.failure is not None:
                raise self.failure
            return
        await self.provider_gate.wait()
        if self.text:
            self.callbacks["on_transcription"](self.text, True)
            if self.text_injection_enabled:
                self.injected.append(self.text)
                self.callbacks["on_text_injected"](self.text)
        self.callbacks["on_status_change"]("Stopped")
        self.provider_completed.set()
        self.finished.set()
        if self.failure is not None:
            raise self.failure


@dataclass
class _Harness:
    controller: web_api.ScriberWebController
    pipelines: list[_ContinuationPipeline]
    injected: list[str]
    pipeline_created: asyncio.Event
    stop_tasks: list[asyncio.Task] = field(default_factory=list)
    cleanup_gates: list[asyncio.Event] = field(default_factory=list)

    async def start(self, text: str, *, post_process: bool = False, target: DictationTarget | None = None):
        assert await self.controller.start_listening(post_process=post_process, dictation_target=target) is None
        pipeline = self.pipelines[-1]
        pipeline.text = text
        await asyncio.wait_for(pipeline.ready.wait(), 5.0)
        return pipeline, self.controller._current

    def stop(self):
        outcome = self.controller.request_async_stop_listening()
        assert outcome["stopScheduled"] is True
        task = self.controller._background_stop_task
        assert task is not None
        self.stop_tasks.append(task)
        return task


@pytest_asyncio.fixture
async def continuation(monkeypatch, controller_database):
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.setenv("SCRIBER_PREWARM_MODELS_ON_STARTUP", "0")
    monkeypatch.setenv("SCRIBER_PREWARM_STT_ON_STARTUP", "0")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_ENABLED", True)
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_ENGINE", "cloud")
    pipelines: list[_ContinuationPipeline] = []
    injected: list[str] = []
    pipeline_created = asyncio.Event()

    def construct(**kwargs):
        pipeline = _ContinuationPipeline(injected=injected, **kwargs)
        pipelines.append(pipeline)
        pipeline_created.set()
        return pipeline

    monkeypatch.setattr(web_api, "ScriberPipeline", construct)
    controller = web_api.ScriberWebController(asyncio.get_running_loop())
    controller._live_toggle_start_grace_seconds = 0
    monkeypatch.setattr(controller, "_select_available_provider", lambda: "azure_mai")
    monkeypatch.setattr(controller, "_schedule_live_provider_tls_prewarm", MagicMock())
    monkeypatch.setattr(controller, "_validate_live_provider_ready", lambda _provider: None)
    monkeypatch.setattr(controller, "_pause_idle_mic_prewarm_for_capture", AsyncMock())
    monkeypatch.setattr(controller, "_resume_idle_mic_prewarm_after_capture", MagicMock())
    monkeypatch.setattr(controller, "_start_mic_watchdog", MagicMock())
    monkeypatch.setattr(controller, "_save_transcript_to_db_async", AsyncMock())
    monkeypatch.setattr(controller, "_broadcast_history_updated", AsyncMock())
    monkeypatch.setattr(controller, "_notify_dictation_insertion_skipped", MagicMock(), raising=False)
    monkeypatch.setattr(controller, "broadcast", AsyncMock())
    for method in (
        "_show_initializing_overlay_async",
        "_show_recording_overlay_async",
        "_show_transcribing_overlay_async",
        "_hide_recording_overlay_async",
    ):
        monkeypatch.setattr(controller, method, MagicMock())

    async def inject(text, **_kwargs):
        injected.append(text)
        return True

    monkeypatch.setattr(controller, "_inject_live_transcript_text", inject)
    harness = _Harness(controller, pipelines, injected, pipeline_created)
    try:
        yield harness
    finally:
        for gate in harness.cleanup_gates:
            gate.set()
        for pipeline in pipelines:
            pipeline.native_confirmation = True
            pipeline.native_gate.set()
            pipeline.provider_gate.set()
        if controller._is_listening:
            harness.stop_tasks.append(asyncio.create_task(controller.stop_listening()))
        if harness.stop_tasks:
            await asyncio.wait_for(asyncio.gather(*harness.stop_tasks, return_exceptions=True), 5)
        claim = web_api._audio_admission_owner(controller).current
        if claim is not None:
            await web_api._release_persistent_audio(controller, claim)
        await controller.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        controller.shutdown()
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_batch_response_timing_stays_with_its_recording_during_continuation(continuation):
    ctl = continuation.controller
    first, first_record = await continuation.start("Erster Gedanke.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    _, second_record = await continuation.start("Nachtrag.")

    # Bounded reads stream the response body and can bypass aiohttp's chunk hook.
    first.callbacks["on_provider_response_complete"]()
    assert ctl._hot_path_has_mark(first_record.id, "provider_response_complete")
    assert not ctl._hot_path_has_mark(second_record.id, "provider_response_complete")
    first.provider_gate.set()
    await asyncio.wait_for(first_stop, 5.0)


@pytest.mark.asyncio
async def test_capture_restarts_before_old_provider_finishes_and_late_text_stays_separate(continuation):
    ctl = continuation.controller
    first, first_record = await continuation.start("Erster Gedanke.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    assert not first_stop.done()
    # A late provider-error cleanup must not take over the finalizer after
    # native release has lowered its busy gate, or replace its insertion chain.
    assert await ctl._emergency_stop_pipeline(session_id=first_record.id) is False

    second, second_record = await continuation.start("Nachtrag.")
    assert second is not first
    assert second_record.id != first_record.id
    assert ctl._persistent_audio_claim.owner_id == second_record.id
    assert second.text_injection_enabled is False
    prior_hide_count = len(ctl._hide_recording_overlay_async.call_args_list)
    first.provider_gate.set()
    await asyncio.wait_for(first_stop, 5.0)

    assert first_record.content_text() == "Erster Gedanke."
    assert second_record.content_text() == ""
    assert ctl._current is second_record
    assert ctl._session_id == second_record.id
    assert ctl._is_listening is True
    assert ctl._active_provider == "azure_mai"
    assert ctl.get_state()["recordingState"] == "recording"
    assert ctl.get_state()["transcribing"] is False
    assert ctl._persistent_audio_claim.owner_id == second_record.id
    assert not any(
        call.kwargs.get("session_id") == first_record.id
        for call in ctl._hide_recording_overlay_async.call_args_list[prior_hide_count:]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_successor", [False, True], ids=["old-finalizer", "successor-cancel"])
async def test_old_finalizer_hide_is_owner_bound_while_successor_is_still_initializing(
    continuation, monkeypatch, cancel_successor
):
    ctl = continuation.controller
    loop = asyncio.get_running_loop()
    calls = []
    old_hide_dispatched = asyncio.Event()
    old_session_id = None

    def record_shell_command(command, payload=None, **_kwargs):
        calls.append((command, payload))
        if command == "overlayHide" and old_session_id is not None:
            loop.call_soon_threadsafe(old_hide_dispatched.set)
        return {"success": True}

    monkeypatch.setattr(native_overlay, "_tauri_overlay_enabled", lambda: True)
    monkeypatch.setattr(native_overlay, "_overlay", native_overlay.RecordingOverlay())
    monkeypatch.setattr(native_overlay, "_call_overlay_response", record_shell_command)
    for method in (
        "_show_initializing_overlay_async",
        "_show_recording_overlay_async",
        "_show_transcribing_overlay_async",
        "_hide_recording_overlay_async",
    ):
        monkeypatch.setattr(ctl, method, getattr(web_api.ScriberWebController, method).__get__(ctl))

    first, first_record = await continuation.start("Erster Gedanke.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    await asyncio.gather(*list(ctl._overlay_tasks))
    old_session_id = first_record.id

    successor_preparing = asyncio.Event()
    successor_release = asyncio.Event()
    continuation.cleanup_gates.append(successor_release)

    async def pause_successor_setup():
        successor_preparing.set()
        await successor_release.wait()

    monkeypatch.setattr(ctl, "_pause_idle_mic_prewarm_for_capture", pause_successor_setup)
    successor_start = asyncio.create_task(ctl.start_listening())
    try:
        await asyncio.wait_for(successor_preparing.wait(), 5.0)
        await asyncio.gather(*list(ctl._overlay_tasks))
        successor_show = calls[-1]
        assert successor_show[0] == "overlayShow"
        assert successor_show[1]["mode"] == "initializing"
        assert successor_show[1]["ownerId"] != old_session_id
        # The old session is still current until the successor pipeline exists.
        assert ctl._session_id == old_session_id
        calls_before_completion = len(calls)
        if cancel_successor:
            successor_stop = continuation.stop()
            successor_release.set()
            await asyncio.wait_for(successor_start, 5.0)
            await asyncio.wait_for(successor_stop, 5.0)
            await asyncio.gather(*list(ctl._overlay_tasks))
            assert ctl._session_id == old_session_id
            assert len(continuation.pipelines) == 1
            assert ("overlayHide", {"expectedOwnerId": successor_show[1]["ownerId"]}) in calls[calls_before_completion:]
        else:
            first.provider_gate.set()
            await asyncio.wait_for(old_hide_dispatched.wait(), 5.0)
            assert ("overlayHide", {"expectedOwnerId": old_session_id}) in calls[calls_before_completion:]
    finally:
        successor_release.set()
        first.provider_gate.set()
        await asyncio.wait_for(successor_start, 5.0)
        await asyncio.wait_for(first_stop, 5.0)
        await asyncio.gather(*list(ctl._overlay_tasks))


@pytest.mark.asyncio
async def test_successor_stop_is_accepted_and_injection_waits_for_prior_text(continuation):
    first, first_record = await continuation.start("Eins.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, second_record = await continuation.start("Zwei.")
    second_stop = continuation.stop()
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)
    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 5.0)
    assert continuation.injected == []
    assert not second_stop.done()

    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5.0)
    assert continuation.injected == ["Eins.", "Zwei."]
    assert first_record.content_text() == "Eins."
    assert second_record.content_text() == "Zwei."
    assert first_record.status == second_record.status == "completed"
    assert continuation.controller._persistent_audio_claim is None


@pytest.mark.asyncio
async def test_gemini_ambiguous_revision_releases_ready_successor_after_safe_deadline(continuation):
    first, _ = await continuation.start("")
    first.callbacks["on_transcription"]("Erster Absatz.", True)
    continuation.injected.append("Erster Absatz.")
    first.callbacks["on_text_injected"]("Erster Absatz.")
    service = GeminiTranscribeLiveSTTService(api_key="secret", final_quiet_seconds=0.01, final_timeout_seconds=0.1)
    service.push_frame = AsyncMock()

    class WebSocket:
        closed = False

        async def send_str(self, value):
            if "audio" in json.loads(value).get("realtimeInput", {}):
                await service._handle_response(
                    json.dumps(
                        {
                            "serverContent": {
                                "interimInputTranscription": {"text": "Offen A erweitert"},
                                "inputTranscription": {"text": "Final A"},
                                "generationComplete": True,
                            }
                        }
                    )
                )

        async def close(self):
            self.closed = True

    service._ws = WebSocket()
    await service._handle_response(json.dumps({"serverContent": {"interimInputTranscription": {"text": "Offen A"}}}))
    service._pcm_buffer.extend(bytes(3200))
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, _ = await continuation.start("Nachtrag.")
    second_stop = continuation.stop()
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)
    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 5.0)
    assert continuation.injected == ["Erster Absatz."]
    assert not second_stop.done()

    async def drain():
        try:
            await service._close(wait_for_final=True)
        finally:
            first.provider_gate.set()

    # No correlated turn ID exists, so even a ready successor must wait for
    # the ambiguous predecessor's full deadline before inserting in order.
    draining = asyncio.create_task(drain())
    await asyncio.sleep(0.04)
    assert not draining.done()
    assert not second_stop.done()
    await asyncio.wait_for(draining, 5.0)
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5.0)
    assert continuation.injected == ["Erster Absatz.", "Nachtrag."]
    assert not service._terminal_failure


@pytest.mark.asyncio
async def test_three_overlapping_dictations_keep_capture_order(continuation):
    sessions = []
    for text in ("Eins.", "Zwei.", "Drei."):
        pipeline, record = await continuation.start(text)
        stop_task = continuation.stop()
        await asyncio.wait_for(pipeline.capture_stopped.wait(), 5.0)
        sessions.append((pipeline, record, stop_task))
    for pipeline, _record, _task in reversed(sessions[1:]):
        pipeline.provider_gate.set()
        await asyncio.wait_for(pipeline.provider_completed.wait(), 5.0)
    assert continuation.injected == []

    sessions[0][0].provider_gate.set()
    await asyncio.wait_for(asyncio.gather(*(session[2] for session in sessions)), 5.0)
    assert continuation.injected == ["Eins.", "Zwei.", "Drei."]
    assert [session[1].content_text() for session in sessions] == continuation.injected


@pytest.mark.asyncio
async def test_prior_provider_failure_does_not_block_successor_completion(continuation):
    first, first_record = await continuation.start("")
    first.failure = RuntimeError("synthetic provider failure")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, second_record = await continuation.start("Nachtrag bleibt erhalten.")
    second_stop = continuation.stop()
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)
    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 5.0)
    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5.0)

    assert first_record.status == "failed"
    assert second_record.status == "completed"
    assert continuation.injected == ["Nachtrag bleibt erhalten."]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [None, "stop", "cancel", "ptt_release", "shutdown"])
async def test_successor_waits_for_durable_release_without_holding_capture_lock(continuation, monkeypatch, interrupt):
    ctl = continuation.controller
    owner = web_api._audio_admission_owner(ctl)
    first, record = await continuation.start("Eins.")
    loop = asyncio.get_running_loop()
    releasing, commit = asyncio.Event(), threading.Event()
    release = owner.store.release

    def blocked_release(claim):
        if claim.owner_id == record.id:
            loop.call_soon_threadsafe(releasing.set)
            assert commit.wait(10)
        return release(claim)

    monkeypatch.setattr(owner.store, "release", blocked_release)
    stop = continuation.stop()
    try:
        await asyncio.wait_for(releasing.wait(), 5)
        press = PushToTalkCommand(str(uuid4()), 1)
        start = (
            ctl.start_live_mic(LiveMicStartCommand(False, None, False, press))
            if interrupt == "ptt_release"
            else ctl.start_listening()
        )
        successor = asyncio.create_task(start, eager_start=True)
        # A concurrent loss handler still has to inspect the stopped producer.
        assert not ctl._listening_lock.locked()
        assert not successor.done() and ctl._pipeline is None
        assert owner.current.owner_id == record.id and first.native_stopped
        if interrupt == "stop":
            assert ctl.request_async_stop_listening()["alreadyFinalizing"]
        elif interrupt == "cancel":
            successor.cancel()
            with pytest.raises(asyncio.CancelledError):
                await successor
        elif interrupt == "ptt_release":
            assert ctl.request_live_mic_stop(PushToTalkCommand(press.gesture_id, 2)).payload["stopAccepted"]
        elif interrupt == "shutdown":
            ctl.begin_shutdown()
    finally:
        commit.set()

    if interrupt == "ptt_release":
        assert (await asyncio.wait_for(successor, 5)).payload["pushToTalkIgnored"]
    elif interrupt != "cancel":
        assert await asyncio.wait_for(successor, 5) is None
    await asyncio.wait_for(first.capture_stopped.wait(), 5)
    assert not stop.done()  # Provider finalization remains independent.
    if interrupt is None:
        assert len(continuation.pipelines) == 2 and ctl._pipeline is continuation.pipelines[1]
        assert owner.current.owner_id == ctl._current.id != record.id
    else:
        assert len(continuation.pipelines) == 1 and owner.current is None
        assert ctl._pending_live_mic_start is None
    first.provider_gate.set()
    await asyncio.wait_for(stop, 5)
    assert continuation.injected == ["Eins."]


@pytest.mark.asyncio
async def test_early_lease_release_failure_preserves_pending_provider_text(continuation, monkeypatch):
    ctl = continuation.controller
    first, first_record = await continuation.start("Dieser Text darf nicht verloren gehen.")
    release = web_api._release_persistent_audio
    attempts = 0

    async def transient_release_failure(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary admission store failure")
        return await release(*args, **kwargs)

    monkeypatch.setattr(web_api, "_release_persistent_audio", transient_release_failure)
    stop_task = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    assert not stop_task.done()
    assert ctl._is_stopping is True
    assert ctl._persistent_audio_claim.owner_id == first_record.id
    first.provider_gate.set()
    await asyncio.wait_for(stop_task, 5.0)

    assert first_record.status == "completed"
    assert first_record.content_text() == "Dieser Text darf nicht verloren gehen."
    assert continuation.injected == ["Dieser Text darf nicht verloren gehen."]
    assert ctl._persistent_audio_claim is None


@pytest.mark.asyncio
@pytest.mark.parametrize("second_fails", [False, True])
async def test_openrouter_can_prepare_the_next_draft_but_inserts_in_order(continuation, monkeypatch, second_fails):
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_MODEL", "openai/gpt-oss-120b:cerebras")
    first_started, release_first, second_ready = asyncio.Event(), asyncio.Event(), asyncio.Event()
    continuation.cleanup_gates.append(release_first)

    async def polish(text, **kwargs):
        if text == "Eins.":
            first_started.set()
            await release_first.wait()
        else:
            assert text == "Zwei."
            second_ready.set()
            if second_fails:
                raise RuntimeError("unavailable")
        return "Poliert: " + text

    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    first, _ = await continuation.start("Eins.", post_process=True)
    first_stop = continuation.stop()
    first.provider_gate.set()
    await asyncio.wait_for(first_started.wait(), 5.0)
    second, _ = await continuation.start("Zwei.", post_process=True)
    second_stop = continuation.stop()
    second.provider_gate.set()
    await asyncio.wait_for(second_ready.wait(), 5.0)
    assert continuation.injected == []
    release_first.set()
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5.0)
    assert continuation.injected == ["Poliert: Eins.", "Zwei." if second_fails else "Poliert: Zwei."]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "model", "limit", "expected"),
    [
        ("test-key", "openai/gpt-oss-120b:cerebras", 32, True),
        ("test-key", "openai/gpt-oss-120b:cerebras", 1, False),
        ("", "openai/gpt-oss-120b:cerebras", 32, False),
        ("test-key", "gemini-3-flash", 32, False),
    ],
)
async def test_openrouter_key_is_refreshed_only_while_azure_transcribes(
    continuation, monkeypatch, key, model, limit, expected
):
    ctl = continuation.controller
    transport = ctl._provider_http_transport
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_MODEL", model)
    monkeypatch.setattr(web_api.Config, "OPENROUTER_API_KEY", key)
    monkeypatch.setenv("SCRIBER_PROVIDER_HTTP_CONNECTION_LIMIT", str(limit))
    monkeypatch.setenv("SCRIBER_PROVIDER_HTTP_CONNECTIONS_PER_HOST", "8")
    monkeypatch.setenv("SCRIBER_PROVIDER_HTTP_KEEPALIVE_SECONDS", "60")
    await transport.session()
    refresh = AsyncMock()
    monkeypatch.setattr(transport, "prewarm_origin", refresh)
    polish = AsyncMock(return_value="Fertig.")
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    try:
        pipeline, _ = await continuation.start("Entwurf.", post_process=True)
        # The key must never leave the device before the user stops.
        refresh.assert_not_awaited()
        task = continuation.stop()
        await asyncio.wait_for(pipeline.capture_stopped.wait(), 5.0)
        polish.assert_not_awaited()
        if expected:
            refresh.assert_awaited_once_with(
                "https://openrouter.ai/api/v1/key", provider="openrouter", min_interval_seconds=15.0, api_key=key
            )
        else:
            refresh.assert_not_awaited()
        pipeline.provider_gate.set()
        await asyncio.wait_for(task, 5.0)
        polish.assert_awaited_once()
        assert continuation.injected == ["Fertig."]
    finally:
        await transport.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("post_process", [False, True])
async def test_provider_sockets_stay_warm_only_while_recording(continuation, monkeypatch, post_process):
    ctl = continuation.controller
    transport = ctl._provider_http_transport
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_MODEL", "openai/gpt-oss-120b:cerebras")
    monkeypatch.setattr(
        ctl,
        "_schedule_live_provider_tls_prewarm",
        web_api.ScriberWebController._schedule_live_provider_tls_prewarm.__get__(ctl),
    )
    monkeypatch.setattr("src.runtime.provider_http._keepalive_seconds_setting", lambda: 0.04)
    renewed = []
    renewed_twice = asyncio.Event()

    async def prewarm(url, *, provider, min_interval_seconds=30.0):
        transport._prewarmed_origins[url] = time.monotonic()
        if min_interval_seconds == 0.0:
            renewed.append(provider)
            if renewed.count("azure_mai") == 2:
                renewed_twice.set()
        return True

    monkeypatch.setattr(transport, "prewarm_origin", prewarm)
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", AsyncMock(return_value="Fertig."))
    pipeline, _ = await continuation.start("Entwurf.", post_process=post_process)
    await asyncio.wait_for(renewed_twice.wait(), 5.0)
    assert set(renewed) == ({"azure_mai", "openrouter"} if post_process else {"azure_mai"})

    stop = continuation.stop()
    await asyncio.wait_for(pipeline.capture_stopped.wait(), 5.0)
    count = len(renewed)
    await asyncio.sleep(0.1)
    assert len(renewed) == count
    pipeline.provider_gate.set()
    await asyncio.wait_for(stop, 5.0)
    assert await ctl._wait_for_detached_tasks() == 0


@pytest.mark.asyncio
async def test_polishing_and_write_do_not_wait_for_stop_ui_but_finish_event_does(continuation, monkeypatch):
    ctl = continuation.controller
    sent = []
    release_status, inserted = asyncio.Event(), asyncio.Event()
    continuation.cleanup_gates.append(release_status)

    async def broadcast(payload):
        if payload["type"] == "transcribing":
            await release_status.wait()
        sent.append(payload["type"])

    async def inject(text, **_kwargs):
        assert text == "Fertig."
        inserted.set()
        return True

    monkeypatch.setattr(ctl, "broadcast", broadcast)
    monkeypatch.setattr(ctl, "_inject_live_transcript_text", inject)
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", AsyncMock(return_value="Fertig."))
    pipeline, _ = await continuation.start("Entwurf.", post_process=True)
    task = continuation.stop()
    pipeline.provider_gate.set()
    await asyncio.wait_for(inserted.wait(), 5.0)
    assert not task.done() and "session_finished" not in sent
    release_status.set()
    await asyncio.wait_for(task, 5.0)
    assert sent.index("transcribing") < sent.index("session_finished")


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmation", [False, None])
async def test_unconfirmed_native_stop_keeps_capture_exclusive(continuation, confirmation):
    ctl = continuation.controller
    first, first_record = await continuation.start("Eins.")
    first.native_confirmation = confirmation
    continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    assert ctl._persistent_audio_claim.owner_id == first_record.id
    assert ctl._is_stopping is True

    command = LiveMicStartCommand(post_process=True, tauri_hotkey_marker=None, provider_replay_activation=False)
    await ctl.start_live_mic(command)
    assert len(continuation.pipelines) == 1
    assert ctl._persistent_audio_claim.owner_id == first_record.id
    ctl.request_async_stop_listening()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmation", [False, None, True])
async def test_pipeline_exit_keeps_native_owner_until_confirmed_stop_retry(continuation, confirmation):
    ctl = continuation.controller
    first, first_record = await continuation.start("")
    first.native_confirmation = confirmation
    first.native_stopped = True
    task = ctl._pipeline_task
    first.finished.set()
    await asyncio.wait_for(task, 5.0)
    await ctl._wait_for_detached_tasks()

    if confirmation is not True:
        assert ctl.get_state()["nativeCleanupPending"] is True
        assert ctl._persistent_audio_claim is not None
        assert ctl._persistent_audio_claim.owner_id == first_record.id
        error = await ctl.start_listening()
        assert error is not None and error.code == "recording_cleanup_pending"
        assert len(continuation.pipelines) == 1

        first.native_confirmation = True
        first.provider_gate.set()
        outcome = ctl.request_async_stop_listening()
        assert outcome["stopScheduled"] is True
        await asyncio.wait_for(ctl._background_stop_task, 5.0)

    assert ctl._persistent_audio_claim is None
    assert ctl.get_state()["nativeCleanupPending"] is False
    second, second_record = await continuation.start("Nachtrag.")
    assert second is not first
    assert ctl._persistent_audio_claim.owner_id == second_record.id


@pytest.mark.asyncio
async def test_failed_stop_retries_exact_native_owner_without_republishing_transcript(continuation, monkeypatch):
    ctl = continuation.controller
    first, first_record = await continuation.start("Erster Gedanke.")
    first.native_confirmation = False
    first.failure = RuntimeError("Native microphone stop was not confirmed")
    first.provider_gate.set()
    await asyncio.wait_for(continuation.stop(), 5.0)
    assert ctl._persistent_audio_claim.owner_id == first_record.id
    assert ctl._pending_live_mic_native_cleanup[1] is first
    saved_before_retry = ctl._save_transcript_to_db_async.await_count

    outcome = await ctl.stop_live_mic()
    assert outcome.status == 400
    assert outcome.payload["code"] == "recording_cleanup_pending"
    assert ctl._persistent_audio_claim.owner_id == first_record.id

    first.native_confirmation = True
    store = web_api._audio_admission_owner(ctl).store
    original_release = store.release

    def fail_release(_claim):
        raise OSError("temporary admission storage failure")

    monkeypatch.setattr(store, "release", fail_release)
    assert (await ctl.stop_live_mic()).status == 400
    assert ctl._persistent_audio_claim.owner_id == first_record.id
    monkeypatch.setattr(store, "release", original_release)
    # Downstream failure stays sticky even after native cleanup succeeds.
    assert (await ctl.stop_live_mic()).status == 200
    assert ctl._persistent_audio_claim is None
    assert ctl._save_transcript_to_db_async.await_count == saved_before_retry
    assert continuation.injected == ["Erster Gedanke."]
    second, second_record = await continuation.start("Nachtrag.")
    assert second is not first
    assert ctl._persistent_audio_claim.owner_id == second_record.id
    assert await ctl._emergency_stop_pipeline(session_id=first_record.id) is False
    assert ctl._persistent_audio_claim.owner_id == second_record.id


@pytest.mark.asyncio
async def test_second_stop_during_admission_release_is_not_a_failed_cleanup(continuation, monkeypatch):
    ctl = continuation.controller
    first, _first_record = await continuation.start("Erster Gedanke.")
    store = web_api._audio_admission_owner(ctl).store
    original_release = store.release
    release_started = threading.Event()
    release_gate = threading.Event()

    def slow_release(claim):
        release_started.set()
        assert release_gate.wait(15.0)
        return original_release(claim)

    monkeypatch.setattr(store, "release", slow_release)
    # Without an early capture receipt the finalizer itself releases admission.
    first.callbacks["on_capture_stopped"] = AsyncMock()
    first.provider_gate.set()
    first_stop = continuation.stop()
    try:
        assert await asyncio.to_thread(release_started.wait, 5.0)
        assert ctl._pending_live_mic_native_cleanup is not None
        # The running stop still owns this cleanup. It has not failed.
        second_stop = await asyncio.wait_for(ctl.stop_live_mic(), 5.0)
    finally:
        release_gate.set()
    await asyncio.wait_for(first_stop, 5.0)

    assert second_stop.status == 200
    assert ctl._persistent_audio_claim is None
    assert ctl.get_state()["nativeCleanupPending"] is False
    assert continuation.injected == ["Erster Gedanke."]


@pytest.mark.asyncio
async def test_audio_lease_loss_retries_failed_emergency_cleanup(continuation):
    ctl = continuation.controller
    first, first_record = await continuation.start("")
    first.native_confirmation = None
    first.provider_gate.set()
    assert await ctl._emergency_stop_pipeline(session_id=first_record.id) is False
    owner = web_api._audio_admission_owner(ctl)
    claim = owner.current
    assert claim.owner_id == first_record.id

    first.native_confirmation = True
    await owner.note_loss(claim, reason="test_lease_expired")
    assert owner.current is None
    assert ctl._pending_live_mic_native_cleanup is None
    assert ctl._is_stopping is False


@pytest.mark.asyncio
async def test_shutdown_retries_retained_native_cleanup_after_pipeline_exit(continuation):
    ctl = continuation.controller
    first, _first_record = await continuation.start("")
    first.native_confirmation = False
    first.native_stopped = True
    task = ctl._pipeline_task
    first.finished.set()
    await task
    await ctl._wait_for_detached_tasks()
    assert ctl._persistent_audio_claim is not None

    first.native_confirmation = True
    first.provider_gate.set()
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
    assert ctl._persistent_audio_claim is None
    assert ctl._pending_live_mic_native_cleanup is None


@pytest.mark.asyncio
async def test_temporary_prewarm_stop_timeout_retains_claim_after_pipeline_exit(continuation, monkeypatch):
    ctl = continuation.controller
    first, record = await continuation.start("")
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0.0)
    manager = ctl._mic_prewarm
    manager._pending_stop_prewarm_id = "still-stopping"
    monkeypatch.setattr(manager, "stop", lambda **_kwargs: None)
    task = ctl._pipeline_task
    first.native_stopped = True
    first.finished.set()
    await task
    await ctl._wait_for_detached_tasks()
    assert ctl._persistent_audio_claim.owner_id == record.id

    def confirm_stop(**_kwargs):
        manager._pending_stop_prewarm_id = None

    monkeypatch.setattr(manager, "stop", confirm_stop)
    first.provider_gate.set()
    assert (await ctl.stop_live_mic()).status == 200
    assert ctl._persistent_audio_claim is None
    assert not manager.is_active


@pytest.mark.asyncio
async def test_constructor_failure_keeps_failed_lease_release_available_for_stop_retry(continuation, monkeypatch):
    ctl = continuation.controller
    owner = web_api._audio_admission_owner(ctl)
    store = owner.store
    cleanup_visible = asyncio.Event()

    async def observe_state(payload):
        if payload.get("type") == "state" and payload.get("nativeCleanupPending") is True:
            cleanup_visible.set()

    monkeypatch.setattr(ctl, "broadcast", observe_state)

    def fail_constructor(**_kwargs):
        raise RuntimeError("synthetic pipeline construction failure")

    def fail_release(_claim):
        raise OSError("temporary admission storage failure")

    with monkeypatch.context() as faults:
        faults.setattr(web_api, "ScriberPipeline", fail_constructor)
        faults.setattr(store, "release", fail_release)
        with pytest.raises(RuntimeError, match="synthetic pipeline construction failure"):
            await ctl.start_listening()

    claim = owner.current
    assert claim is not None
    assert ctl.get_state()["nativeCleanupPending"] is True
    await asyncio.wait_for(cleanup_visible.wait(), 5.0)
    assert not continuation.pipelines
    error = await ctl.start_listening()
    assert error is not None and error.code == "recording_cleanup_pending"

    stop = ctl.request_async_stop_listening()
    assert stop["stopScheduled"] is True
    await asyncio.wait_for(ctl._background_stop_task, 5.0)
    assert owner.current is None
    assert ctl.get_state()["nativeCleanupPending"] is False
    _pipeline, record = await continuation.start("Nachtrag.")
    assert record.id != claim.owner_id
    assert owner.current.owner_id == record.id


@pytest.mark.asyncio
async def test_stop_cancels_start_queued_during_native_stop(continuation):
    ctl = continuation.controller
    first, _record = await continuation.start("Eins.")
    first.native_gate.clear()
    stop_task = continuation.stop()
    await asyncio.wait_for(first.stop_started.wait(), 5.0)
    command = LiveMicStartCommand(post_process=True, tauri_hotkey_marker=None, provider_replay_activation=False)
    await ctl.start_live_mic(command)
    assert ctl.get_state()["micStartPending"] is True
    outcome = ctl.request_async_stop_listening()
    assert outcome["stopAccepted"] is True
    assert ctl.get_state()["micStartPending"] is False
    first.native_gate.set()
    first.provider_gate.set()
    await asyncio.wait_for(stop_task, 5.0)
    assert len(continuation.pipelines) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_successor", [False, True])
async def test_new_start_queued_behind_cancelled_start_is_eventually_admitted(
    continuation, monkeypatch, cancel_successor
):
    ctl = continuation.controller
    starting = asyncio.Event()
    finish_setup = asyncio.Event()
    continuation.cleanup_gates.append(finish_setup)
    continuation_ready = asyncio.Event()
    allow_continuation = asyncio.Event()
    continuation.cleanup_gates.append(allow_continuation)
    original_continue = ctl._start_pending_live_mic

    async def hold_continuation():
        continuation_ready.set()
        await allow_continuation.wait()
        await original_continue()

    if cancel_successor:
        monkeypatch.setattr(ctl, "_start_pending_live_mic", hold_continuation)

    async def pause():
        starting.set()
        await finish_setup.wait()

    monkeypatch.setattr(ctl, "_pause_idle_mic_prewarm_for_capture", pause)
    first_start = asyncio.create_task(ctl.start_listening())
    await asyncio.wait_for(starting.wait(), 5.0)
    stop = continuation.stop()
    second_start = asyncio.create_task(ctl.start_listening(post_process=True))
    # The stop wrapper admits its own finalizer on the next event-loop turn;
    # this later start can reach the shared lock before that finalizer.
    await asyncio.sleep(0)
    finish_setup.set()
    await asyncio.wait_for(asyncio.gather(first_start, second_start, stop), 5.0)
    if cancel_successor:
        await asyncio.wait_for(continuation_ready.wait(), 5.0)
        ctl.request_async_stop_listening()
        allow_continuation.set()
    await ctl._wait_for_detached_tasks()
    assert ctl._pending_live_mic_start is None
    if cancel_successor:
        assert not continuation.pipelines
        assert not ctl._is_listening
    else:
        assert len(continuation.pipelines) == 1
        assert ctl._is_listening
        assert ctl._session_id in ctl._post_processing_session_ids


@pytest.mark.asyncio
async def test_stop_revokes_dispatched_continuation_waiting_for_admission(continuation, monkeypatch):
    ctl = continuation.controller
    dispatched = asyncio.Event()
    original = ctl._execute_live_mic_start

    async def execute(command, **kwargs):
        dispatched.set()
        return await original(command, **kwargs)

    monkeypatch.setattr(ctl, "_execute_live_mic_start", execute)
    ctl._queue_live_mic_start()
    background = asyncio.create_task(asyncio.sleep(0))
    await background
    ctl._background_stop_task = background
    async with ctl._listening_lock:
        ctl._on_background_stop_done(background)
        await asyncio.wait_for(dispatched.wait(), 5.0)
        ctl.request_async_stop_listening()
    await ctl._wait_for_detached_tasks()

    assert not continuation.pipelines
    assert ctl._pending_live_mic_start is None
    assert web_api._audio_admission_owner(ctl).current is None


@pytest.mark.asyncio
async def test_start_immediately_after_stop_request_is_retained_before_finalizer_runs(continuation):
    ctl = continuation.controller
    first, _record = await continuation.start("Eins.")
    first.native_gate.clear()
    continuation.stop()
    command = LiveMicStartCommand(post_process=True, tauri_hotkey_marker=None, provider_replay_activation=False)
    await ctl.start_live_mic(command)

    assert ctl.get_state()["micStartPending"] is True
    assert len(continuation.pipelines) == 1
    ctl.request_async_stop_listening()
    assert ctl.get_state()["micStartPending"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("post_process", [False, True], ids=["dictation-hotkey", "post-processing-hotkey"])
async def test_queued_hotkey_start_begins_at_native_release(continuation, post_process, monkeypatch):
    ctl = continuation.controller
    first, _record = await continuation.start("Eins.")
    first.native_gate.clear()
    stop_task = continuation.stop()
    await asyncio.wait_for(first.stop_started.wait(), 5.0)
    pressed_target = DictationTarget(311, 100000000000000123, 12345)
    current = pressed_target
    dispatch = MagicMock()
    monkeypatch.setattr(ctl, "_spawn_detached_threadsafe", dispatch)
    monkeypatch.setattr("src.web_api_live_mic_control.capture_dictation_target", lambda: current)
    if post_process:
        ctl._dispatch_post_processing_hotkey_toggle()
    else:
        ctl._dispatch_hotkey_toggle()
    current = DictationTarget(311, 100000000000000123, 23456)
    await dispatch.call_args.args[0]()
    assert ctl.get_state()["micStartPending"] is True
    continuation.pipeline_created.clear()
    first.native_gate.set()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    await asyncio.wait_for(continuation.pipeline_created.wait(), 5.0)
    assert len(continuation.pipelines) == 2
    second = continuation.pipelines[-1]
    await asyncio.wait_for(second.ready.wait(), 5.0)

    assert second.callbacks["injection_target_guard"].target == pressed_target
    assert not stop_task.done()
    assert ctl._is_listening is True
    assert (ctl._session_id in ctl._post_processing_session_ids) is post_process
    assert second.text_injection_enabled is False
    assert ctl.get_state()["micStartPending"] is False


@pytest.mark.asyncio
async def test_silence_timeout_only_stops_its_current_capture_once(continuation):
    ctl = continuation.controller
    first, _first_record = await continuation.start("Eins.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, second_record = await continuation.start("Zwei.")
    first.callbacks["on_silence_timeout"]()
    assert ctl._is_listening is True
    assert ctl._session_id == second_record.id
    assert ctl._background_stop_task is None

    second.callbacks["on_silence_timeout"]()
    second_stop = ctl._background_stop_task
    assert second_stop is not None
    continuation.stop_tasks.append(second_stop)
    second.callbacks["on_silence_timeout"]()
    assert ctl._background_stop_task is second_stop
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)
    assert ctl.get_state()["micStartPending"] is False
    first.provider_gate.set()
    second.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop), 5.0)
    assert continuation.injected == ["Eins.", "Zwei."]


@pytest.mark.asyncio
async def test_shutdown_drains_every_finalizer_before_closing_polisher(continuation, monkeypatch):
    ctl = continuation.controller
    first, _first_record = await continuation.start("Eins.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, _second_record = await continuation.start("Zwei.")
    second_stop = continuation.stop()
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)

    async def close_polisher():
        continuation.injected.append("polisher closed")

    close = AsyncMock(side_effect=close_polisher)
    monkeypatch.setattr(ctl._local_polisher, "close", close)
    drain = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0))
    continuation.stop_tasks.append(drain)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(drain), 0.05)
    close.assert_not_awaited()
    assert not first_stop.cancelled()
    assert not second_stop.cancelled()

    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 5.0)
    first.provider_gate.set()
    assert await asyncio.wait_for(drain, 5.0) == 0
    close.assert_awaited_once()
    assert continuation.injected == ["Eins.", "Zwei.", "polisher closed"]
    assert ctl._live_mic_finalizer_tasks == set()
    assert ctl._live_mic_finalization_done == {}


@pytest.mark.asyncio
async def test_cancelled_stop_caller_cannot_release_successor_before_old_text_finishes(continuation):
    first, first_record = await continuation.start("Eins bleibt erhalten.")
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, _second_record = await continuation.start("Zwei folgt danach.")
    second_stop = continuation.stop()
    await asyncio.wait_for(second.capture_stopped.wait(), 5.0)
    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 5.0)

    first_stop.cancel()
    done, _pending = await asyncio.wait({second_stop}, timeout=0.05)
    assert not done
    assert continuation.injected == []
    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(first_stop, second_stop, return_exceptions=True), 5.0)

    assert first_record.status == "completed"
    assert first_record.content_text() == "Eins bleibt erhalten."
    assert continuation.injected == ["Eins bleibt erhalten.", "Zwei folgt danach."]


@pytest.mark.asyncio
async def test_shutdown_timeout_does_not_cancel_transcript_finalization(continuation):
    ctl = continuation.controller
    first, first_record = await continuation.start("Spätes Ergebnis bleibt erhalten.")
    stop_task = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)

    pending = await ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.01)
    assert pending > 0
    assert ctl._live_mic_finalizer_tasks
    assert not stop_task.done()
    first.provider_gate.set()
    await asyncio.wait_for(stop_task, 5.0)

    assert first_record.content_text() == "Spätes Ergebnis bleibt erhalten."
    assert first_record.status == "completed"
    assert continuation.injected == ["Spätes Ergebnis bleibt erhalten."]


@pytest.mark.asyncio
async def test_shutdown_waits_for_admitted_finalizer_blocked_on_capture_lock(continuation, monkeypatch):
    ctl = continuation.controller
    pipeline, _record = await continuation.start("Noch glätten.", post_process=True)
    admitted = asyncio.Event()
    spawn = ctl._live_mic_finalizer_supervisor.spawn

    def observe_admission(*args, **kwargs):
        task = spawn(*args, **kwargs)
        admitted.set()
        return task

    close = AsyncMock(side_effect=lambda: continuation.injected.append("polisher closed"))

    async def polish(record, **_kwargs):
        close.assert_not_awaited()
        continuation.injected.append("Poliert: " + record.content_text())

    monkeypatch.setattr(ctl._live_mic_finalizer_supervisor, "spawn", observe_admission)
    monkeypatch.setattr(ctl._local_polisher, "close", close)
    monkeypatch.setattr(ctl, "_post_process_and_inject_live_transcript", polish)
    await ctl._listening_lock.acquire()
    lock_held_by_test = True
    try:
        stop_task = continuation.stop()
        await asyncio.wait_for(admitted.wait(), 5.0)
        assert not pipeline.stop_started.is_set()
        drain = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0))
        continuation.stop_tasks.append(drain)
        done, _pending = await asyncio.wait({drain}, timeout=0.05)
        assert not done
        close.assert_not_awaited()
        ctl._listening_lock.release()
        lock_held_by_test = False
        await asyncio.wait_for(pipeline.capture_stopped.wait(), 5.0)
        close.assert_not_awaited()
        pipeline.provider_gate.set()
        await asyncio.wait_for(stop_task, 5.0)
        assert await asyncio.wait_for(drain, 5.0) == 0
    finally:
        if lock_held_by_test:
            ctl._listening_lock.release()

    assert continuation.injected == ["Poliert: Noch glätten.", "polisher closed"]
    assert ctl._live_mic_finalizer_tasks == set()


@pytest.mark.asyncio
async def test_shutdown_admits_queued_stop_before_sealing_polisher_dependencies(continuation, monkeypatch):
    ctl = continuation.controller
    pipeline, record = await continuation.start("Vorgemerkter Stopp.", post_process=True)
    close = AsyncMock(side_effect=lambda: continuation.injected.append("polisher closed"))

    async def polish(record, **_kwargs):
        close.assert_not_awaited()
        continuation.injected.append("Poliert: " + record.content_text())

    monkeypatch.setattr(ctl._local_polisher, "close", close)
    monkeypatch.setattr(ctl, "_post_process_and_inject_live_transcript", polish)
    stop_task = continuation.stop()
    pipeline.provider_gate.set()
    # Enter shutdown before the scheduled stop-request waiter gets a turn.
    assert await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0) == 0
    await asyncio.wait_for(stop_task, 5.0)

    assert record.status == "completed"
    assert continuation.injected == ["Poliert: Vorgemerkter Stopp.", "polisher closed"]
    assert ctl._live_mic_finalizer_supervisor.sealed


@pytest.mark.asyncio
async def test_shutdown_seals_finalizer_admission_before_polisher_close(continuation, monkeypatch):
    ctl = continuation.controller
    closing = asyncio.Event()
    allow_close = asyncio.Event()
    continuation.cleanup_gates.append(allow_close)

    async def close_polisher():
        closing.set()
        await allow_close.wait()

    monkeypatch.setattr(ctl._local_polisher, "close", close_polisher)
    finalize = AsyncMock()
    monkeypatch.setattr(ctl, "_stop_listening_session", finalize)
    drain = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0))
    continuation.stop_tasks.append(drain)
    await asyncio.wait_for(closing.wait(), 5.0)
    assert ctl._live_mic_finalizer_supervisor.sealed
    assert await ctl.stop_listening() is None
    finalize.assert_not_awaited()
    allow_close.set()
    assert await asyncio.wait_for(drain, 5.0) == 0


@pytest.mark.asyncio
async def test_push_to_talk_release_before_delayed_press_cannot_start_capture(continuation):
    ctl = continuation.controller
    app = web.Application()
    register_live_mic_routes(app, control=ctl, replay=MagicMock(pending_activation=False))
    gesture = str(uuid4())
    async with TestClient(TestServer(app)) as client:
        released = await client.post(
            "/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": gesture, "revision": 2}}
        )
        assert released.status == 202
        pressed = await client.post("/api/live-mic/start", json={"pushToTalk": {"gestureId": gesture, "revision": 1}})
        assert pressed.status == 200
        assert not continuation.pipelines
        assert web_api._audio_admission_owner(ctl).current is None


@pytest.mark.asyncio
async def test_delayed_overlay_stop_does_not_cancel_a_queued_successor(continuation):
    ctl = continuation.controller
    first, record = await continuation.start("Eins.")
    first.native_gate.clear()
    finalizer = continuation.stop()
    await asyncio.wait_for(first.stop_started.wait(), 5.0)

    command = LiveMicStartCommand(post_process=True, tauri_hotkey_marker=None, provider_replay_activation=False)
    await ctl.start_live_mic(command)
    assert ctl.get_state()["micStartPending"] is True
    late = ctl.request_live_mic_stop(expected_session_id=record.id)
    assert late.status == 202
    assert late.payload["alreadyFinalizing"]
    assert ctl.get_state()["micStartPending"] is True

    continuation.pipeline_created.clear()
    first.native_gate.set()
    await asyncio.wait_for(continuation.pipeline_created.wait(), 5.0)
    successor = continuation.pipelines[-1]
    assert successor is not first
    successor.provider_gate.set()
    await asyncio.wait_for(successor.ready.wait(), 5.0)
    first.provider_gate.set()
    await finalizer


@pytest.mark.asyncio
async def test_scoped_stop_rechecks_ownership_after_waiting_for_capture(continuation, monkeypatch):
    ctl = continuation.controller
    first, record = await continuation.start("Eins.")
    first.provider_gate.set()
    waiting = asyncio.Event()
    release = asyncio.Event()
    continuation.cleanup_gates.append(release)
    finalize = ctl._stop_listening_session

    async def delayed_finalizer(stop_owner, *, expected_session_id):
        if expected_session_id:
            waiting.set()
            await release.wait()
        return await finalize(stop_owner, expected_session_id=expected_session_id)

    monkeypatch.setattr(ctl, "_stop_listening_session", delayed_finalizer)
    outcome = ctl.request_live_mic_stop(expected_session_id=record.id)
    assert outcome.payload["stopScheduled"]
    delayed = ctl._background_stop_task
    continuation.stop_tasks.append(delayed)
    await asyncio.wait_for(waiting.wait(), 5.0)

    # A different control finishes the first capture before the scheduled
    # overlay finalizer actually gets to run.
    await asyncio.wait_for(ctl.stop_listening(), 5.0)
    second, successor = await continuation.start("Zwei.")
    second.provider_gate.set()
    release.set()
    await asyncio.wait_for(delayed, 5.0)
    assert ctl._session_id == successor.id
    assert ctl._is_listening
    assert not second.stop_started.is_set()


@pytest.mark.asyncio
async def test_delayed_overlay_stop_cannot_stop_a_new_dictation(continuation):
    ctl = continuation.controller
    app = web.Application()
    register_live_mic_routes(app, control=ctl, replay=MagicMock(pending_activation=False))
    first, old_record = await continuation.start("Vorher.")
    first.provider_gate.set()
    await asyncio.wait_for(continuation.stop(), 5.0)
    second, current_record = await continuation.start("Nachher.")
    second.provider_gate.set()
    async with TestClient(TestServer(app)) as client:
        stale = await client.post("/api/live-mic/stop-request", json={"expectedSessionId": old_record.id})
        assert stale.status == 409
        assert ctl._is_listening
        assert ctl._session_id == current_record.id
        assert not second.stop_started.is_set()

        # The Windows shell formats the same UUID with hyphens.
        current = await client.post(
            "/api/live-mic/stop-request", json={"expectedSessionId": str(UUID(current_record.id))}
        )
        assert current.status == 202
        assert (await current.json())["stopAccepted"]
        await asyncio.wait_for(second.stop_started.wait(), 5.0)


@pytest.mark.asyncio
async def test_push_to_talk_late_release_cannot_stop_successor(continuation):
    ctl = continuation.controller
    app = web.Application()
    register_live_mic_routes(app, control=ctl, replay=MagicMock(pending_activation=False))
    old_gesture, new_gesture = str(uuid4()), str(uuid4())
    async with TestClient(TestServer(app)) as client:
        await client.post("/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": old_gesture, "revision": 2}})
        await client.post("/api/live-mic/start", json={"pushToTalk": {"gestureId": new_gesture, "revision": 3}})
        pipeline = continuation.pipelines[-1]
        pipeline.provider_gate.set()
        await asyncio.wait_for(pipeline.ready.wait(), 5.0)
        await client.post("/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": old_gesture, "revision": 2}})
        assert ctl._background_stop_task is None
        assert ctl._is_listening
        await client.post("/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": new_gesture, "revision": 4}})
        await asyncio.wait_for(pipeline.stop_started.wait(), 5.0)
        assert ctl._background_stop_task is not None
        await ctl._background_stop_task
        assert not ctl._is_listening
        ui_pipeline, _ = await continuation.start("UI recording")
        pressed = await client.post(
            "/api/live-mic/start", json={"pushToTalk": {"gestureId": old_gesture, "revision": 5}}
        )
        assert (await pressed.json())["pushToTalkIgnored"] is True
        await client.post("/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": old_gesture, "revision": 6}})
        assert ctl._is_listening
        assert not ui_pipeline.stop_started.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("release_early", [False, True])
async def test_push_to_talk_press_overtakes_active_gestures_release(continuation, release_early):
    ctl = continuation.controller
    old = PushToTalkCommand(str(uuid4()), 1)
    new = PushToTalkCommand(str(uuid4()), 3)
    first_target = DictationTarget(4321, 134_567_890_123_456_789, 55555)
    next_target = DictationTarget(4321, 134_567_890_123_456_789, 66666)
    await ctl.start_live_mic(LiveMicStartCommand(False, None, False, old, first_target))
    first = continuation.pipelines[-1]
    await asyncio.wait_for(first.ready.wait(), 5.0)
    first.native_gate.clear()
    continuation.pipeline_created.clear()

    # Independent HTTP workers deliver press B before release A.
    command = LiveMicStartCommand(False, None, False, new, next_target)
    result = await ctl.start_live_mic(command)
    assert result.status == 202
    assert ctl._pending_live_mic_start == command
    previous_stop = ctl._background_stop_task
    assert previous_stop is not None
    continuation.stop_tasks.append(previous_stop)
    await asyncio.wait_for(first.stop_started.wait(), 5.0)
    # A has no accepted release. Neither its press nor B's press can
    # substitute for the missing destination.
    assert first.injection_target_guard.target is None
    late = ctl.request_live_mic_stop(PushToTalkCommand(old.gesture_id, 2), dictation_target=first_target)
    assert late.payload["pushToTalkIgnored"]
    assert ctl._pending_live_mic_start == command
    release = PushToTalkCommand(new.gesture_id, 4)
    if release_early:
        ctl.request_live_mic_stop(release)
    first.native_gate.set()
    if not release_early:
        await asyncio.wait_for(continuation.pipeline_created.wait(), 5.0)
        second = continuation.pipelines[-1]
        await asyncio.wait_for(second.ready.wait(), 5.0)
        assert second.injection_target_guard.target == next_target
        assert first.injection_target_guard.target is None
        assert ctl.request_live_mic_stop(release, dictation_target=first_target).payload["stopScheduled"]
        assert second.injection_target_guard.target == first_target
        continuation.stop_tasks.append(ctl._background_stop_task)
        second.provider_gate.set()
    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(*continuation.stop_tasks), 5.0)
    await ctl._wait_for_detached_tasks()
    assert len(continuation.pipelines) == (1 if release_early else 2)
    assert not ctl._is_listening
    assert ctl._pending_live_mic_start is None
    assert ctl._push_to_talk_owner is None
    assert web_api._audio_admission_owner(ctl).current is None


@pytest.mark.asyncio
async def test_push_to_talk_release_during_prior_save_cannot_restart_without_a_target(continuation, monkeypatch):
    ctl = continuation.controller
    first, _ = await continuation.start("Eins.")
    # No early capture callback. The finalizer must release admission itself.
    first.callbacks["on_capture_stopped"] = AsyncMock()
    writing = asyncio.Event()
    saved = asyncio.Event()
    continuation.cleanup_gates.append(saved)

    async def save(_record):
        writing.set()
        await saved.wait()

    monkeypatch.setattr(ctl, "_save_transcript_to_db_async", save)
    previous_stop = continuation.stop()
    await asyncio.wait_for(first.stop_started.wait(), 5.0)
    new = PushToTalkCommand(str(uuid4()), 1)
    command = LiveMicStartCommand(False, None, False, new, DictationTarget(4321, 134_567_890_123_456_789, 66666))
    assert (await ctl.start_live_mic(command)).status == 202
    first.provider_gate.set()
    await asyncio.wait_for(writing.wait(), 5.0)
    ctl.request_live_mic_stop(PushToTalkCommand(new.gesture_id, 2))
    assert ctl._pending_live_mic_start is None
    saved.set()
    await asyncio.wait_for(previous_stop, 5.0)
    await ctl._wait_for_detached_tasks()
    assert continuation.pipelines == [first]
    assert not ctl._is_listening
    assert ctl._pending_live_mic_start is None
    assert web_api._audio_admission_owner(ctl).current is None


@pytest.mark.asyncio
async def test_push_to_talk_release_cancels_press_waiting_for_audio_admission(continuation, monkeypatch):
    ctl = continuation.controller
    app = web.Application()
    register_live_mic_routes(app, control=ctl, replay=MagicMock(pending_activation=False))
    gesture = str(uuid4())
    entered = asyncio.Event()
    original = ctl.start_listening

    async def waiting_start(**kwargs):
        entered.set()
        return await original(**kwargs)

    monkeypatch.setattr(ctl, "start_listening", waiting_start)
    async with TestClient(TestServer(app)) as client:
        async with ctl._listening_lock:
            press = asyncio.create_task(
                client.post("/api/live-mic/start", json={"pushToTalk": {"gestureId": gesture, "revision": 1}})
            )
            await asyncio.wait_for(entered.wait(), 5.0)
            release = await client.post(
                "/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": gesture, "revision": 2}}
            )
            assert release.status == 202
        response = await asyncio.wait_for(press, 5.0)
        assert (await response.json())["pushToTalkIgnored"] is True
        assert not continuation.pipelines


@pytest.mark.asyncio
async def test_push_to_talk_queued_press_keeps_ownership_through_capture_release(continuation):
    ctl = continuation.controller
    old, _ = await continuation.start("old")
    old.native_gate.clear()
    old_stop = continuation.stop()
    await asyncio.wait_for(old.stop_started.wait(), 5.0)
    app = web.Application()
    register_live_mic_routes(app, control=ctl, replay=MagicMock(pending_activation=False))
    gesture = str(uuid4())
    successor_gesture = str(uuid4())
    async with TestClient(TestServer(app)) as client:
        target = {"processId": 4321, "processCreationTime100ns": 134_567_890_123_456_789, "windowHandle": 55555}
        response = await client.post(
            "/api/live-mic/start",
            json={"pushToTalk": {"gestureId": gesture, "revision": 1}, "dictationTarget": target},
        )
        assert response.status == 202
        assert "dictationTarget" not in await response.text()
        response = await client.post(
            "/api/live-mic/start",
            json={
                "pushToTalk": {"gestureId": successor_gesture, "revision": 3},
                "dictationTarget": {**target, "windowHandle": 66666},
            },
        )
        assert response.status == 202
        await client.post("/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": gesture, "revision": 2}})
        continuation.pipeline_created.clear()
        old.native_gate.set()
        await asyncio.wait_for(continuation.pipeline_created.wait(), 5.0)
        new = continuation.pipelines[-1]
        assert new is not old
        assert new.callbacks["injection_target_guard"].target == DictationTarget(4321, 134_567_890_123_456_789, 66666)
        new.provider_gate.set()
        await asyncio.wait_for(new.ready.wait(), 5.0)
        await client.post(
            "/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": successor_gesture, "revision": 4}}
        )
        await asyncio.wait_for(new.stop_started.wait(), 5.0)
        old.provider_gate.set()
        await old_stop


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["release_then_press", "press_then_release", "both_released"])
async def test_push_to_talk_new_press_during_startup(continuation, monkeypatch, order):
    ctl = continuation.controller
    entered = asyncio.Event()
    release = asyncio.Event()
    continuation.cleanup_gates.append(release)
    original = web_api._live_mic_audio_conflict

    async def conflict(controller):
        entered.set()
        await release.wait()
        return await original(controller)

    monkeypatch.setattr(web_api, "_live_mic_audio_conflict", conflict)
    app = web.Application()
    register_live_mic_routes(app, control=ctl, replay=MagicMock(pending_activation=False))
    first, second = str(uuid4()), str(uuid4())
    accepted_b = asyncio.Event()
    original_accept = ctl._accept_push_to_talk_start

    def accept(marker):
        result = original_accept(marker)
        if marker.gesture_id == second:
            accepted_b.set()
        return result

    monkeypatch.setattr(ctl, "_accept_push_to_talk_start", accept)
    async with TestClient(TestServer(app)) as client:
        start_a = asyncio.create_task(
            client.post("/api/live-mic/start", json={"pushToTalk": {"gestureId": first, "revision": 1}})
        )
        await asyncio.wait_for(entered.wait(), 5.0)
        release_a = {"pushToTalk": {"gestureId": first, "revision": 2}}
        if order == "release_then_press":
            await client.post("/api/live-mic/stop-request", json=release_a)
        target = {"processId": 4321, "processCreationTime100ns": 134_567_890_123_456_789, "windowHandle": 66666}
        start_b = asyncio.create_task(
            client.post(
                "/api/live-mic/start",
                json={"pushToTalk": {"gestureId": second, "revision": 3}, "dictationTarget": target},
            )
        )
        # A still owns admission. B must revoke A before it can create a pipeline.
        await asyncio.wait_for(accepted_b.wait(), 5.0)
        if order != "release_then_press":
            late = await client.post("/api/live-mic/stop-request", json=release_a)
            assert (await late.json())["pushToTalkIgnored"]
        if order == "both_released":
            await client.post("/api/live-mic/stop-request", json={"pushToTalk": {"gestureId": second, "revision": 4}})
        cleanup = ctl._background_stop_task
        assert cleanup is not None
        continuation.stop_tasks.append(cleanup)
        release.set()
        superseded = await asyncio.wait_for(start_a, 5.0)
        assert (await superseded.json())["pushToTalkIgnored"]
        result = await asyncio.wait_for(start_b, 5.0)
        await asyncio.wait_for(cleanup, 5.0)
        if order == "both_released":
            await ctl._wait_for_detached_tasks()
            assert not continuation.pipelines
            assert not ctl._is_listening
            assert ctl._pending_live_mic_start is None
            assert ctl._push_to_talk_owner is None
            assert web_api._audio_admission_owner(ctl).current is None
            return
        assert (await result.json()).get("pushToTalkIgnored") is not True
        await asyncio.wait_for(continuation.pipeline_created.wait(), 5.0)
        assert len(continuation.pipelines) == 1
        assert continuation.pipelines[0].injection_target_guard.target == DictationTarget(
            4321, 134_567_890_123_456_789, 66666
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_retained", [False, True])
async def test_hotkey_pressed_during_an_emergency_stop_records_or_is_dropped(continuation, claim_retained):
    ctl = continuation.controller
    pipeline, record = await continuation.start("hello")
    pipeline.native_gate.clear()
    stopping = asyncio.create_task(
        ctl._emergency_stop_pipeline(session_id=record.id, release_audio_claim=not claim_retained)
    )
    await asyncio.wait_for(pipeline.stop_started.wait(), 5.0)
    pressed = await ctl.start_live_mic(
        LiveMicStartCommand(post_process=False, tauri_hotkey_marker=None, provider_replay_activation=False)
    )
    assert pressed.payload["micStartPending"]
    pipeline.native_gate.set()
    pipeline.provider_gate.set()
    await stopping

    if claim_retained:
        # The microphone is not free. The next press must start, not cancel.
        assert ctl._pending_live_mic_start is None
        assert not ctl._is_listening
        return
    async with asyncio.timeout(2):
        while not ctl._is_listening:
            await asyncio.sleep(0.01)
    assert ctl._pending_live_mic_start is None
    assert len(continuation.pipelines) == 2


@pytest.mark.asyncio
async def test_emergency_stop_orders_real_injector_drain_before_successor_and_shutdown(continuation, monkeypatch):
    from pipecat.frames.frames import TranscriptionFrame

    from src.injector import TextInjector
    from src.pipeline import Pipeline, PipelineParams, PipelineWorker, ScriberPipeline, WorkerRunner

    ctl = continuation.controller
    original, record = await continuation.start("")
    previous_task = ctl._pipeline_task
    injector = TextInjector(inject_immediately=True)
    first_insert_started, release_insert = threading.Event(), threading.Event()

    def insert(text):
        if text == "A1 ":
            first_insert_started.set()
            assert release_insert.wait(10)
        continuation.injected.append(text)

    monkeypatch.setattr(injector, "_inject_text", insert)
    pipeline = ScriberPipeline(service_name="soniox")
    pipeline.pipeline = Pipeline([injector])
    pipeline.text_injector = injector
    pipeline.task = PipelineWorker(
        pipeline.pipeline,
        params=PipelineParams(),
        enable_rtvi=False,
        enable_turn_tracking=False,
        idle_timeout_secs=None,
        check_dangling_tasks=False,
    )
    pipeline.runner = WorkerRunner(handle_sigint=False, handle_sigterm=False, check_dangling_tasks=False)
    await pipeline.runner.add_workers(pipeline.task)
    pipeline.is_active = True
    pipeline._start_done.clear()
    ready = asyncio.Event()

    @pipeline.runner.event_handler("on_ready")
    async def on_ready(_runner):
        ready.set()

    async def run():
        try:
            await pipeline.runner.run()
        finally:
            pipeline.is_active = False
            pipeline._start_done.set()

    old_task = asyncio.create_task(run())
    ctl._pipeline, ctl._pipeline_task = pipeline, old_task
    original.finished.set()
    await previous_task
    await asyncio.wait_for(ready.wait(), 5.0)
    close = AsyncMock()
    monkeypatch.setattr(ctl._local_polisher, "close", close)
    try:
        await pipeline.task.queue_frame(TranscriptionFrame(text="A1", user_id="u", timestamp="now"))
        assert await asyncio.to_thread(first_insert_started.wait, 5.0)
        await pipeline.task.queue_frame(TranscriptionFrame(text="A2", user_id="u", timestamp="now"))
        async with asyncio.timeout(2):
            while injector._pending_immediate != ["A2 "]:
                await asyncio.sleep(0)
        record.append_final_text("A1")
        record.append_final_text("A2")
        # Exercise ScriberPipeline.stop and Pipecat's actual cancellation path.
        # The native capture is free even though its first paste is still held.
        assert await ctl._emergency_stop_pipeline(session_id=record.id)
        assert web_api._audio_admission_owner(ctl).current is None
        assert not ctl._is_stopping
        successor, _ = await continuation.start("B1")
        assert successor.text_injection_enabled is False
        next_stop = continuation.stop()
        successor.provider_gate.set()
        await asyncio.wait_for(successor.provider_completed.wait(), 5.0)
        assert continuation.injected == []
        # A bounded shutdown must retain the real output drain and must not
        # close its finalizer dependencies while A1/A2 still own insertion.
        assert await ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.01) > 0
        close.assert_not_awaited()
        release_insert.set()
        await asyncio.wait_for(asyncio.gather(old_task, next_stop), 5.0)
        await asyncio.wait_for(ctl._local_polishing_close_task, 5.0)
        assert continuation.injected == ["A1 ", "A2 ", "B1"]
        close.assert_awaited_once()
        assert ctl._live_mic_finalizer_tasks == set()
        assert ctl._live_mic_insertion_done == {}
    finally:
        release_insert.set()
        await asyncio.wait_for(asyncio.gather(old_task, return_exceptions=True), 5)
        await injector.flush_async()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "post_process, injection_disabled, predecessor_finished, focus_changed",
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (False, False, True, False),
        (False, False, False, True),
    ],
    ids=["raw", "failed-polishing-uses-raw", "injection-disabled", "predecessor-already-finished", "changed-window"],
)
async def test_failed_deferred_successor_inserts_raw_speech_in_order(
    continuation, monkeypatch, post_process, injection_disabled, predecessor_finished, focus_changed
):
    from src import injector

    ctl = continuation.controller
    target = DictationTarget(311, 100000000000000123, 12345)
    first, _ = await continuation.start("A", target=target)
    first_stop = continuation.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 5.0)
    second, second_record = await continuation.start("B", post_process=post_process, target=target)
    assert not second.text_injection_enabled
    # Speech arrived during capture, before the provider failed. It was held
    # for insertion because the preceding session still owns the output lane.
    second.callbacks["on_transcription"]("B", True)
    second.text = ""
    second.provider_gate.set()
    polish = AsyncMock()
    monkeypatch.setattr(ctl, "_post_process_and_inject_live_transcript", polish)
    # Exercise the real controller/injector guard, replacing only OS boundaries.
    monkeypatch.setattr(
        ctl, "_inject_live_transcript_text", web_api.ScriberWebController._inject_live_transcript_text.__get__(ctl)
    )
    monkeypatch.setattr(web_api.Config, "DISABLE_TEXT_INJECTION", injection_disabled)
    monkeypatch.setattr(web_api.Config, "INJECT_METHOD", "paste")
    monkeypatch.setattr(injector, "HAS_GUI", True)
    foreground = DictationTarget(311, 100000000000000123, 34567) if focus_changed else target
    monkeypatch.setattr("src.runtime.dictation_target.capture_dictation_target", lambda: foreground)

    def paste(text, **_kwargs):
        continuation.injected.append(text.strip())
        return True

    monkeypatch.setattr(injector, "_paste_text", paste)
    if predecessor_finished:
        first.provider_gate.set()
        await asyncio.wait_for(first_stop, 5.0)
    assert await ctl._emergency_stop_pipeline(session_id=second_record.id)
    assert second_record.status == "failed"
    assert second_record.content_text() == "B"
    third, _ = await continuation.start("C", target=foreground)
    if not predecessor_finished:
        assert not third.text_injection_enabled
    third_stop = continuation.stop()
    third.provider_gate.set()
    await asyncio.wait_for(third.provider_completed.wait(), 5.0)
    if not predecessor_finished:
        assert continuation.injected == []
    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(first_stop, third_stop), 5.0)
    assert continuation.injected == (["A"] if injection_disabled else ["A", "C"] if focus_changed else ["A", "B", "C"])
    if focus_changed:
        assert second.injection_target_guard.reason == "target_changed"
        assert second_record in ctl._history
    polish.assert_not_awaited()


@pytest.fixture
def durable_recorder(continuation, monkeypatch, tmp_path):
    ctl = continuation.controller
    assert tmp_path / "transcripts.db" == database._DB_PATH
    database.init_database()
    monkeypatch.setattr(web_api.Config, "DISABLE_TEXT_INJECTION", False)
    monkeypatch.setattr(ctl, "_notify_live_mic_failure_async", MagicMock())
    monkeypatch.setattr(ctl, "_record_provider_failure", MagicMock())
    monkeypatch.setattr(
        ctl, "_save_transcript_to_db_async", web_api.ScriberWebController._save_transcript_to_db_async.__get__(ctl)
    )
    yield continuation
    database._close_all_connections()


def _missed_insertions(controller):
    return [
        call.args[0]
        for call in controller.broadcast.await_args_list
        if call.args[0]["type"] == "dictation_insertion_skipped"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", ["", "Anfang."])
async def test_emergency_stop_retains_finals_from_the_provider_drain(durable_recorder, earlier):
    ctl = durable_recorder.controller
    # Post-processing was requested. There was no immediate insertion.
    pipeline, record = await durable_recorder.start("Schluss.", post_process=True)
    if earlier:
        pipeline.callbacks["on_transcription"](earlier, True)
    pipeline.provider_gate.set()
    assert await ctl._emergency_stop_pipeline(session_id=record.id)
    await asyncio.gather(*ctl._live_mic_finalizer_tasks)

    assert pipeline.provider_completed.is_set()
    expected = "\n\n".join(filter(None, (earlier, "Schluss.")))
    saved = database.get_transcript(record.id)
    assert saved["status"] == "failed"
    assert saved["content"] == expected
    assert (await ctl.get_transcript(record.id))["content"] == expected
    assert _missed_insertions(ctl) == [
        {"type": "dictation_insertion_skipped", "transcriptId": record.id, "reason": "target_unavailable"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("crashed", [False, True])
async def test_unexpected_runner_exit_reports_uncopied_partial_once_after_saving(
    durable_recorder, monkeypatch, crashed
):
    ctl = durable_recorder.controller
    if crashed:
        pipeline_type = _ContinuationPipeline
        run = pipeline_type.start

        async def fail_after_capture(self):
            await run(self)
            raise RuntimeError("Simulated runner failure")

        monkeypatch.setattr(pipeline_type, "start", fail_after_capture)

    saved_at_notice = []
    monkeypatch.setattr(
        ctl,
        "_notify_dictation_insertion_skipped",
        lambda _reason: saved_at_notice.append(database.get_transcript(record.id)),
    )
    pipeline, record = await durable_recorder.start("", post_process=True)
    pipeline.callbacks["on_transcription"]("Teilsatz.", True)
    pipeline.native_stopped = True
    task = ctl._pipeline_task
    pipeline.finished.set()
    await asyncio.gather(task, return_exceptions=True)
    await ctl._wait_for_detached_tasks()

    saved = database.get_transcript(record.id)
    assert saved["status"] == "failed"
    assert saved["content"] == "Teilsatz."
    assert _missed_insertions(ctl) == [
        {"type": "dictation_insertion_skipped", "transcriptId": record.id, "reason": "target_unavailable"}
    ]
    assert saved_at_notice == [saved]
    errors = [call.args[0] for call in ctl.broadcast.await_args_list if call.args[0]["type"] == "error"]
    assert [event.get("sessionId") for event in errors] == [record.id]
    ctl._notify_live_mic_failure_async.assert_called_once()


@pytest.mark.asyncio
async def test_skipped_insertion_can_be_recovered_by_id_even_if_storage_fails(durable_recorder, monkeypatch):
    ctl = durable_recorder.controller
    pipeline, record = await durable_recorder.start("")
    pipeline.callbacks["on_transcription"]("Zwischenstand.", True)
    monkeypatch.setattr(database, "save_transcript", MagicMock(side_effect=OSError("Simulated write failure")))
    monkeypatch.setattr(web_api, "_TRANSCRIPT_PERSIST_RETRY_DELAYS", (0,))
    pipeline.provider_gate.set()
    await durable_recorder.stop()

    assert record._persistence_failed
    assert database.get_transcript(record.id) is None
    (notice,) = _missed_insertions(ctl)
    assert notice["transcriptId"] == record.id
    assert (await ctl.get_transcript(notice["transcriptId"]))["content"] == "Zwischenstand."


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True])
async def test_emergency_stop_saves_late_final_after_capture_was_released(durable_recorder, monkeypatch, removed):
    ctl = durable_recorder.controller
    finish_drain = asyncio.Event()
    durable_recorder.cleanup_gates.append(finish_drain)
    start = _ContinuationPipeline.start

    async def delayed_drain(self):
        try:
            await start(self)
        finally:
            # The runner can outlive the emergency stop's bounded join.
            await finish_drain.wait()
            self.callbacks["on_transcription"]("Nachtrag.", True)

    monkeypatch.setattr(_ContinuationPipeline, "start", delayed_drain)
    pipeline, record = await durable_recorder.start("", post_process=True)
    pipeline.callbacks["on_transcription"]("Anfang.", True)
    pipeline.provider_gate.set()
    assert await ctl._emergency_stop_pipeline(session_id=record.id)
    assert database.get_transcript(record.id)["content"] == "Anfang."
    if removed:
        status, _ = await ctl.delete_transcript_record(record.id)
        assert status == "deleted"
    successor, following = await durable_recorder.start("Nächster Gedanke.")
    finish_drain.set()
    await asyncio.wait_for(asyncio.gather(*ctl._live_mic_finalizer_tasks), 5.0)
    assert following.content_text() == ""
    assert record.id not in ctl._live_mic_finalizing_records
    if removed:
        assert database.get_transcript(record.id) is None
        assert _missed_insertions(ctl) == []
    else:
        assert database.get_transcript(record.id)["content"] == "Anfang.\n\nNachtrag."
        assert [event["transcriptId"] for event in _missed_insertions(ctl)] == [record.id]
    successor.provider_gate.set()
    await durable_recorder.stop()


@pytest.mark.asyncio
async def test_previous_session_final_does_not_remove_current_interim(continuation):
    ctl = continuation.controller
    ctl._session_id = "current"
    ctl._queue_transcript_broadcast({"sessionId": "current", "text": "neue Vorschau"}, False)
    ctl._queue_transcript_broadcast({"sessionId": "earlier", "text": "altes Zwischenwort"}, False)
    ctl._queue_transcript_broadcast({"sessionId": "earlier", "text": "Ende."}, True)
    await ctl._transcript_broadcast_task
    assert [call.args[0]["text"] for call in ctl.broadcast.await_args_list] == ["Ende.", "neue Vorschau"]
