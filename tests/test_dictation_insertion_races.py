"""Use real session ownership and ordered injection with synthetic captures and a fake desktop."""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from test_live_mic_continuation import (
    _ContinuationPipeline,
    _missed_insertions,
    continuation as continuation,
    durable_recorder as durable_recorder,
)

from src import database, injector, web_api
from src.api.live_mic_routes import LiveMicStartCommand, PushToTalkCommand
from src.runtime.dictation_target import DictationTarget
from src.runtime.office_text_insert import OfficeInsertOutcome

TARGET = DictationTarget(412, 100000000000000123, 12345)
OTHER = DictationTarget(412, 100000000000000123, 67891)


@pytest.fixture
def recorder(durable_recorder, monkeypatch):
    ctl = durable_recorder.controller
    monkeypatch.setattr(
        ctl, "_inject_live_transcript_text", web_api.ScriberWebController._inject_live_transcript_text.__get__(ctl)
    )
    monkeypatch.setattr(ctl, "_request_soniox_cleanup", AsyncMock())
    monkeypatch.setattr(web_api.Config, "INJECT_METHOD", "paste")
    monkeypatch.setattr(injector, "HAS_GUI", True)
    monkeypatch.setattr("src.runtime.dictation_target.capture_dictation_target", lambda: TARGET)
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", AsyncMock(return_value="Polished."))

    def fake_paste(text, *, target_guard, **_kwargs):
        if not target_guard.allows():
            return False
        durable_recorder.injected.append(text.strip())
        return True

    monkeypatch.setattr(injector, "_paste_text", fake_paste)
    return durable_recorder


@pytest.mark.asyncio
@pytest.mark.parametrize("gesture", ["toggle", "overlay", "python", "python_polish", "ptt"])
@pytest.mark.parametrize("moved_after_stop", [False, True])
async def test_only_the_stop_gesture_chooses_where_a_late_result_goes(recorder, monkeypatch, gesture, moved_after_stop):
    ctl = recorder.controller
    active = OTHER
    monkeypatch.setattr("src.runtime.dictation_target.capture_dictation_target", lambda: active)
    if gesture == "ptt":
        press = PushToTalkCommand(str(uuid4()), 1)
        await ctl.start_live_mic(LiveMicStartCommand(True, None, False, press, OTHER))
        pipeline = recorder.pipelines[-1]
        await asyncio.wait_for(pipeline.ready.wait(), 2)
        pipeline.text = "Raw."
        record = ctl._current
    else:
        pipeline, record = await recorder.start("Raw.", post_process=True, target=OTHER)
    # During capture, focus moves through arbitrary windows. At stop it belongs to TARGET.
    active = TARGET
    if gesture == "toggle":
        outcome = await ctl.resolve_live_mic_toggle(dictation_target=TARGET)
        assert outcome.status == 202
    elif gesture == "overlay":
        refused = ctl.request_live_mic_stop(expected_session_id=uuid4().hex, dictation_target=OTHER)
        assert refused.status == 409
        assert ctl.request_live_mic_stop(expected_session_id=record.id, dictation_target=TARGET).status == 202
    elif gesture == "python":
        await ctl._handle_hotkey_toggle(TARGET)
    elif gesture == "python_polish":
        await ctl._handle_post_processing_hotkey_toggle(TARGET)
    else:
        release = PushToTalkCommand(press.gesture_id, 2)
        assert ctl.request_live_mic_stop(release, dictation_target=TARGET).status == 202
    assert pipeline.injection_target_guard.target == TARGET
    task = ctl._background_stop_task
    recorder.stop_tasks.append(task)
    # A second click queued before the finalizer starts must not redirect this result.
    ctl.request_live_mic_stop(expected_session_id=record.id, dictation_target=OTHER)
    await asyncio.wait_for(pipeline.capture_stopped.wait(), 2)
    if moved_after_stop:
        active = OTHER
    pipeline.provider_gate.set()
    await asyncio.wait_for(task, 2)
    assert database.get_transcript(record.id)["content"] == "Polished."
    assert recorder.injected == ([] if moved_after_stop else ["Polished."])
    assert [item["reason"] for item in _missed_insertions(ctl)] == (["target_changed"] if moved_after_stop else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("start_target", [None, OTHER])
async def test_missing_stop_focus_does_not_fall_back_to_an_earlier_or_later_window(recorder, start_target):
    ctl = recorder.controller
    pipeline, _ = await recorder.start("Raw.", target=start_target, post_process=True)
    await ctl.resolve_live_mic_toggle(dictation_target=None)
    pipeline.provider_gate.set()
    await asyncio.wait_for(ctl._background_stop_task, 2)
    assert recorder.injected == []
    assert [item["reason"] for item in _missed_insertions(ctl)] == ["target_unavailable"]


@pytest.mark.asyncio
@pytest.mark.parametrize("gesture", ["stop", "stop_request"])
async def test_stop_without_an_editor_never_uses_the_start_field(recorder, gesture):
    ctl = recorder.controller
    pipeline, _ = await recorder.start("Raw.", target=TARGET, post_process=True)
    pipeline.provider_gate.set()
    if gesture == "stop":
        await asyncio.wait_for(ctl.stop_live_mic(), 2)
    else:
        assert ctl.request_live_mic_stop().status == 202
        await asyncio.wait_for(ctl._background_stop_task, 2)
    assert recorder.injected == []
    assert [item["reason"] for item in _missed_insertions(ctl)] == ["target_unavailable"]


@pytest.mark.asyncio
async def test_realtime_finals_stay_together_until_stop_and_never_split_between_editors(recorder, monkeypatch):
    ctl = recorder.controller
    pipeline, _ = await recorder.start("", target=OTHER)
    guard = pipeline.injection_target_guard
    owner = injector.TextInjector(inject_immediately=True, target_guard=guard)
    monkeypatch.setattr(injector.FrameProcessor, "process_frame", AsyncMock())
    monkeypatch.setattr(owner, "push_frame", AsyncMock())
    active = OTHER
    monkeypatch.setattr("src.runtime.dictation_target.capture_dictation_target", lambda: active)
    last = replace(TARGET, focus_handle=126)
    for text, window in (("First", OTHER), ("second", None), ("third.", last)):
        active = window
        pipeline.callbacks["on_transcription"](text, True)
        await owner.process_frame(injector.TranscriptionFrame(text=text, user_id="test", timestamp="now"), None)
    assert not recorder.injected and guard.reason is None
    await ctl.resolve_live_mic_toggle(dictation_target=last)
    # Native capture can release the controller slot before the injector
    # finishes. Keep the finalizer that belongs to this exact recording.
    stopped = ctl._background_stop_task
    assert stopped is not None
    recorder.stop_tasks.append(stopped)
    await asyncio.wait_for(pipeline.capture_stopped.wait(), 2)
    assert ctl._background_stop_task is None
    await owner.process_frame(injector.CancelFrame(), None)
    await owner.flush_async()
    pipeline.provider_gate.set()
    await asyncio.wait_for(stopped, 2)
    assert recorder.injected == ["First second third."]
    assert _missed_insertions(ctl) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("immediate", [False, True])
@pytest.mark.parametrize("delete", [False, True])
async def test_emergency_output_in_worker_queue_obeys_deletion(recorder, monkeypatch, immediate, delete):
    ctl = recorder.controller
    pipeline, old = await recorder.start("", target=TARGET)
    pipeline.callbacks["on_transcription"]("First.", True)
    pipeline.provider_gate.set()
    pipeline.text_injector = owner = injector.TextInjector(
        inject_immediately=immediate, target_guard=pipeline.injection_target_guard
    )
    release = threading.Event()
    queued = asyncio.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        # A previous handoff owns the executor. The old dictation is already
        # accepted but no Office or paste operation has started for it.
        blocker = pool.submit(release.wait, 10)
        submit = pool.submit

        def watch_submit(call):
            future = submit(call)
            queued.set()
            return future

        monkeypatch.setattr(pool, "submit", watch_submit)
        monkeypatch.setattr(injector, "_text_injection_executor", lambda: pool)
        try:
            if immediate:
                owner._queue_immediate("First. ")
            else:
                owner._buffer.append("First.")
            assert await ctl._emergency_stop_pipeline(session_id=old.id)
            await asyncio.wait_for(queued.wait(), 2)
            assert database.get_transcript(old.id)["content"] == "First."
            if delete:
                status, _ = await ctl.delete_transcript_record(old.id)
                assert status == "deleted"
                assert database.get_transcript(old.id) is None
            successor, following = await recorder.start("Second.", target=TARGET)
            assert not successor.text_injection_enabled
            stopped = recorder.stop()
            successor.provider_gate.set()
            await asyncio.wait_for(successor.provider_completed.wait(), 2)
            assert not recorder.injected
        finally:
            release.set()
        await asyncio.wait_for(stopped, 3)
        assert blocker.result() is True
    assert database.get_transcript(following.id)["content"] == "Second."
    assert _missed_insertions(ctl) == []
    assert recorder.injected == (["Second."] if delete else ["First.", "Second."])


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_deletion_revokes_office_at_handoff_and_late_synchronous_flush(recorder, monkeypatch, delete):
    ctl = recorder.controller
    ready = threading.Event()
    release = threading.Event()
    writes = []

    def office(text, *, validate_target, **_kwargs):
        assert validate_target()
        ready.set()
        assert release.wait(5)
        if not validate_target():
            return OfficeInsertOutcome.CANCELLED
        writes.append(text.strip())
        return OfficeInsertOutcome.INSERTED

    monkeypatch.setattr(web_api.Config, "INJECT_METHOD", "auto")
    monkeypatch.setattr(injector, "try_insert_office_text", office)
    pipeline, old = await recorder.start("", target=TARGET)
    pipeline.callbacks["on_transcription"]("First.", True)
    pipeline.provider_gate.set()
    pipeline.text_injector = owner = injector.TextInjector(target_guard=pipeline.injection_target_guard)
    owner._buffer.append("First.")
    try:
        assert await ctl._emergency_stop_pipeline(session_id=old.id)
        assert await asyncio.to_thread(ready.wait, 2)
        if delete:
            assert (await ctl.delete_transcript_record(old.id))[0] == "deleted"
    finally:
        release.set()
    await asyncio.wait_for(asyncio.gather(*ctl._live_mic_finalizer_tasks), 2)
    if delete:
        owner._buffer.append("Late.")
        owner.flush()
    assert writes == ([] if delete else ["First."])
    assert not recorder.injected
    assert _missed_insertions(ctl) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("during_stop", [False, True])
async def test_disabling_polishing_preserves_raw_handoff(recorder, monkeypatch, during_stop):
    polish = AsyncMock(return_value="Polished.")
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    pipeline, record = await recorder.start("First.", target=TARGET, post_process=True)
    assert not pipeline.text_injection_enabled
    if during_stop:
        stopped = recorder.stop()
        await asyncio.wait_for(pipeline.capture_stopped.wait(), 2)
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_ENABLED", False)
    pipeline.provider_gate.set()
    await (stopped if during_stop else recorder.stop())
    polish.assert_not_awaited()
    assert database.get_transcript(record.id)["content"] == "First."
    assert recorder.injected == ["First."]
    assert _missed_insertions(recorder.controller) == []
    recorder.controller._hide_recording_overlay_async.assert_any_call(session_id=record.id)


@pytest.mark.asyncio
async def test_polishing_waits_for_last_final_from_draining_runner(recorder, monkeypatch):
    start = _ContinuationPipeline.start
    drained = asyncio.Event()
    inputs = []

    async def finish_runner(pipeline):
        try:
            await start(pipeline)
        finally:
            pipeline.callbacks["on_transcription"]("Final.", True)
            drained.set()

    async def polish(text, **_kwargs):
        inputs.append(text)
        await drained.wait()
        return text + " Polished."

    monkeypatch.setattr(_ContinuationPipeline, "start", finish_runner)
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    pipeline, record = await recorder.start("First.", target=TARGET, post_process=True)
    pipeline.provider_gate.set()
    await asyncio.wait_for(recorder.stop(), 3)
    assert inputs == ["First.\n\nFinal."]
    assert database.get_transcript(record.id)["content"] == "First.\n\nFinal. Polished."
    assert recorder.injected == ["First.\n\nFinal. Polished."]


@pytest.mark.asyncio
async def test_cancelled_polishing_keeps_raw_without_injection_or_stale_overlay(recorder, monkeypatch):
    ctl = recorder.controller
    polish = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    pipeline, old = await recorder.start("First.", target=TARGET, post_process=True)
    pipeline.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(recorder.stop(), return_exceptions=True), 2)
    polish.assert_awaited_once()
    assert database.get_transcript(old.id)["content"] == "First."
    assert recorder.injected == []
    assert [item["transcriptId"] for item in _missed_insertions(ctl)] == [old.id]
    ctl._hide_recording_overlay_async.assert_any_call(session_id=old.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancelled"])
async def test_old_polishing_never_writes_to_successors_window(recorder, monkeypatch, outcome):
    started = asyncio.Event()
    release = asyncio.Event()
    recorder.cleanup_gates.append(release)

    async def polish(text, **_kwargs):
        started.set()
        await release.wait()
        if outcome == "failure":
            raise RuntimeError("test failure")
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return "Polished."

    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    first, old = await recorder.start("First.", target=TARGET, post_process=True)
    earlier = recorder.stop()
    first.provider_gate.set()
    await asyncio.wait_for(started.wait(), 2)
    monkeypatch.setattr("src.runtime.dictation_target.capture_dictation_target", lambda: OTHER)
    second, new = await recorder.start("Second.", target=OTHER)
    assert not second.text_injection_enabled
    later = recorder.stop()
    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 2)
    release.set()
    await asyncio.wait_for(asyncio.gather(earlier, return_exceptions=True), 2)
    await asyncio.wait_for(later, 2)
    assert recorder.injected == ["Second."]
    assert database.get_transcript(old.id)["content"] == ("Polished." if outcome == "success" else "First.")
    assert database.get_transcript(new.id)["content"] == "Second."
    assert [item["transcriptId"] for item in _missed_insertions(recorder.controller)] == [old.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("earlier,delete", [("First.", False), ("First.", True), ("", False)])
async def test_stalled_runner_neither_blocks_successor_nor_injects_late_words(recorder, monkeypatch, earlier, delete):
    ctl = recorder.controller
    start = _ContinuationPipeline.start
    release = asyncio.Event()
    recorder.cleanup_gates.append(release)
    polish = AsyncMock(return_value="Polished.")

    async def stalled(pipeline):
        try:
            await start(pipeline)
        finally:
            if pipeline.text == earlier:
                await release.wait()
                pipeline.callbacks["on_transcription"]("Late.", True)

    monkeypatch.setattr(_ContinuationPipeline, "start", stalled)
    monkeypatch.setattr("src.post_processing.post_process_live_transcript", polish)
    monkeypatch.setattr("src.web_api_live_mic_control._LIVE_MIC_RUNNER_DRAIN_SECONDS", 0.05)
    first, old = await recorder.start(earlier, target=TARGET, post_process=True)
    runner = ctl._pipeline_task
    stopped = recorder.stop()
    await asyncio.wait_for(first.capture_stopped.wait(), 2)
    second, new = await recorder.start("Second.", target=TARGET)
    later = recorder.stop()
    second.provider_gate.set()
    await asyncio.wait_for(second.provider_completed.wait(), 2)
    first.provider_gate.set()
    await asyncio.wait_for(asyncio.gather(stopped, later), 2)
    assert not runner.done()
    assert not ctl._live_mic_insertion_done
    assert not ctl.get_state()["backgroundProcessing"]
    # Shutdown still owns the straggler even though ordered insertion and
    # the visible finalization have both finished.
    assert await ctl._wait_for_detached_tasks(timeout_seconds=0.05) > 0
    assert recorder.injected == ["Second."]
    assert database.get_transcript(old.id)["content"] == earlier
    assert database.get_transcript(new.id)["content"] == "Second."
    if delete:
        assert (await ctl.delete_transcript_record(old.id))[0] == "deleted"
    release.set()
    await asyncio.wait_for(asyncio.gather(runner, return_exceptions=True), 2)
    assert await ctl._wait_for_detached_tasks() == 0
    await ctl._wait_for_pending_transcript_writes()
    assert old.id not in ctl._live_mic_finalizing_records
    assert not ctl._live_mic_finalization_done
    assert not ctl._live_mic_finalizer_owners
    assert recorder.injected == ["Second."]
    polish.assert_not_awaited()
    if delete:
        assert database.get_transcript(old.id) is None
    else:
        assert database.get_transcript(old.id)["content"] == ("First.\n\nLate." if earlier else "Late.")
        assert [item["transcriptId"] for item in _missed_insertions(ctl)] == [old.id]
