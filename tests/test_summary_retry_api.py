import asyncio
import threading
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from src import database, summarization, web_api, web_api_settings_transcripts
from src.core.ws_contracts import validate_event_payload
from src.data.job_store import JobStore
from src.web_api import ScriberWebController, TranscriptRecord


def _failed_summary_record() -> TranscriptRecord:
    now = datetime.now().isoformat()
    return TranscriptRecord(
        id="summary-retry-record",
        title="Durable YouTube transcript",
        date="Today",
        duration="08:49",
        status="completed",
        type="youtube",
        language="de",
        step="Completed",
        content="This durable transcript must be summarized without rerunning STT.",
        summary="## Previous summary",
        summary_format="markdown",
        summary_status="failed",
        summary_error="previous provider timeout",
        created_at=now,
        updated_at=now,
    )


@pytest_asyncio.fixture
async def summary_controller(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    controller = ScriberWebController(asyncio.get_running_loop())
    try:
        yield controller
    finally:
        await controller.drain_background_tasks_for_shutdown(timeout_seconds=1)
        controller.shutdown()
        controller.close_persistence_stores()


@pytest.mark.asyncio
@pytest.mark.parametrize("in_history", [True, False])
async def test_internal_transcript_view_skips_detail_only_storage_reads(summary_controller, monkeypatch, in_history):
    record = _failed_summary_record()
    if in_history:
        summary_controller._add_to_history(record)
    else:
        database.save_transcript(record)

    def forbidden(*_args):
        raise AssertionError("an internal transcript view must not read job or artifact details")

    monkeypatch.setattr(summary_controller._job_store, "transcript_resume_available", forbidden)
    monkeypatch.setattr(summary_controller._transcript_artifacts, "get_completion_evidence", forbidden)
    view = await summary_controller.transcript_view(record.id)
    assert view.content == record.content and view.summary == record.summary
    assert view.summary_status == "failed" and view.status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("read_phase", ["source", "details"])
async def test_detail_read_does_not_return_a_concurrently_deleted_transcript(
    summary_controller, monkeypatch, read_phase
):
    record = _failed_summary_record()
    database.save_transcript(record)
    loop = asyncio.get_running_loop()
    owner, name = (
        (database, "get_transcript") if read_phase == "source" else (summary_controller, "_transcript_detail_fields")
    )
    read = getattr(owner, name)

    def delete_before_worker_returns(transcript_id):
        result = read(transcript_id)
        deleted = threading.Event()

        def _mark() -> None:
            try:
                summary_controller._mark_transcript_deleted(transcript_id)
            finally:
                deleted.set()

        loop.call_soon_threadsafe(_mark)
        assert deleted.wait(timeout=15.0)
        return result

    monkeypatch.setattr(owner, name, delete_before_worker_returns)
    assert await summary_controller.get_transcript(record.id) is None


@pytest.mark.asyncio
async def test_deleted_record_cannot_be_read_from_the_live_cache(summary_controller):
    record = _failed_summary_record()
    summary_controller._add_to_history(record)
    summary_controller._mark_transcript_deleted(record.id)
    assert await summary_controller.transcript_view(record.id) is None


@pytest.mark.asyncio
async def test_loading_saved_content_keeps_buffered_final_segments(summary_controller):
    record = _failed_summary_record()
    database.save_transcript(record)
    original = record.content
    record._content_loaded = False
    record.append_final_text("Last sentence.")
    summary_controller._add_to_history(record)

    view = await summary_controller.transcript_view(record.id)
    assert view.content == original + "\n\nLast sentence."
    assert (await summary_controller.get_transcript(record.id))["content"] == view.content


@pytest.mark.asyncio
async def test_list_renders_only_visible_active_records(summary_controller, monkeypatch):
    records = [_failed_summary_record() for _ in range(3)]
    for index, record in enumerate(records):
        record.id = f"active-{index}"
        record.status = "processing"
        record.created_at = f"2026-01-0{index + 1}"
        summary_controller._add_to_history(record)
    rendered = []
    render = TranscriptRecord.to_public

    def observe(record, *, include_content):
        rendered.append(record.id)
        return render(record, include_content=include_content)

    monkeypatch.setattr(TranscriptRecord, "to_public", observe)
    page = await summary_controller.list_transcripts(offset=1, limit=1)
    assert rendered == ["active-1"]
    assert page["items"][0]["id"] == "active-1"
    assert page["total"] == 3 and page["hasMore"]


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow", ["file", "youtube"])
async def test_failed_initial_save_releases_auto_summary_before_owner_task_finishes(
    summary_controller, monkeypatch, workflow
):
    record = _failed_summary_record()
    record.type = workflow
    summarize = AsyncMock()

    async def fail_before_summary(*_args, **_kwargs):
        assert summary_controller._summary_running(record.id)
        raise web_api.TranscriptPersistenceError("disk unavailable")

    monkeypatch.setattr(web_api.Config, "AUTO_SUMMARIZE", True)
    monkeypatch.setattr(summarization, "summarize_text", summarize)
    monkeypatch.setattr(summary_controller, "_save_transcript_to_db_async", fail_before_summary)
    with pytest.raises(web_api.TranscriptPersistenceError, match="disk unavailable"):
        await summary_controller._complete_media_content(
            record, workflow=workflow, provider="soniox", content=record.content, started_at=0
        )
    assert not summary_controller._summary_running(record.id)
    summarize.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("in_history", [True, False], ids=["live", "detached"])
@pytest.mark.parametrize("result", ["completed", "rejected", "failed", "cancelled"])
async def test_summary_releases_registration_when_call_finishes_in_living_owner(
    summary_controller, monkeypatch, in_history, result
):
    controller = summary_controller
    record = _failed_summary_record()
    await controller._save_transcript_to_db_async(record, require_success=True)
    if in_history:
        controller._add_to_history(record)
    broadcast = AsyncMock()
    monkeypatch.setattr(controller, "_broadcast_history_updated", broadcast)
    provider_started = asyncio.Event()
    summary_finished = asyncio.Event()
    release_owner = asyncio.Event()
    outcomes = []

    async def summarize(*_args, **_kwargs):
        provider_started.set()
        if result == "rejected":
            raise ValueError("Choose another summary model")
        if result == "failed":
            raise RuntimeError("private provider failure")
        if result == "cancelled":
            await asyncio.Event().wait()
        return "A replacement summary"

    async def owner():
        try:
            outcome = await controller.summarize_transcript(record.id)
            outcomes.append(outcome.kind)
        except asyncio.CancelledError:
            outcomes.append("cancelled")
        summary_finished.set()
        await release_owner.wait()

    monkeypatch.setattr(summarization, "summarize_text", summarize)
    task = asyncio.create_task(owner())
    try:
        await asyncio.wait_for(provider_started.wait(), 10)
        if result == "cancelled":
            task.cancel()
        await asyncio.wait_for(summary_finished.wait(), 10)
        assert outcomes == [result]
        assert not task.done()
        assert record.id not in controller._summary_tasks
        persisted = database.get_transcript(record.id)
        assert persisted["status"] == "completed"
        assert persisted["summaryStatus"] == ("completed" if result == "completed" else "failed")
        reason = {"completed": "summary_completed", "cancelled": "summary_canceled"}.get(result, "summary_failed")
        assert [call.kwargs["reason"] for call in broadcast.await_args_list] == ["summary_pending", reason]
        if result == "cancelled":
            assert persisted["summaryError"] == "Summary canceled"
    finally:
        release_owner.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_history", [True, False], ids=["live", "detached"])
async def test_view_tracks_summary_without_restarting_it(summary_controller, monkeypatch, in_history):
    controller = summary_controller
    record = _failed_summary_record()
    await controller._save_transcript_to_db_async(record, require_success=True)
    if in_history:
        controller._add_to_history(record)
    entered = asyncio.Event()
    finish = asyncio.Event()
    broadcast = AsyncMock()
    monkeypatch.setattr(controller, "_broadcast_history_updated", broadcast)

    async def failing_summary(*_args, **_kwargs):
        entered.set()
        await finish.wait()
        raise RuntimeError("private failure")

    monkeypatch.setattr(summarization, "summarize_text", failing_summary)
    owner = asyncio.create_task(controller.summarize_transcript(record.id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        pending = await controller.transcript_view(record.id)
        assert pending.summary_running and pending.summary_status == "pending"
        detail = await controller.get_transcript(record.id)
        item = (await controller.list_transcripts())["items"][0]
        assert detail["summaryRunning"] is item["summaryRunning"] is True
        assert detail["progress"] == item["progress"]
        assert detail["progress"]["phase"] == "summary"
        assert set(detail["progress"]) == {"phase", "phaseStartedAt", "sampledAt"}
    finally:
        finish.set()
        outcome = await owner
    assert outcome.kind == "failed"
    failed = await controller.transcript_view(record.id)
    assert not failed.summary_running and failed.summary_status == "failed"
    assert failed.summary == record.summary and failed.content == record.content
    assert "progress" not in await controller.get_transcript(record.id)
    assert [call.kwargs["reason"] for call in broadcast.await_args_list] == ["summary_pending", "summary_failed"]


@pytest.mark.asyncio
async def test_pending_summary_after_restart_has_no_running_owner(summary_controller):
    record = _failed_summary_record()
    record.mark_summary_pending()
    await summary_controller._save_transcript_to_db_async(record, require_success=True)
    detail = await summary_controller.get_transcript(record.id)
    assert detail["summaryStatus"] == "pending"
    assert detail["summaryRunning"] is False
    assert "progress" not in detail
    assert detail["summary"] == record.summary
    for query in ("", "Durable"):
        page = await summary_controller.list_transcripts(query=query, transcript_type="youtube")
        assert page["items"][0]["summaryRunning"] is False
        assert "progress" not in page["items"][0]
        assert page["items"][0]["summaryStatus"] == "pending"


@pytest.mark.asyncio
async def test_cancelled_detail_read_releases_summary_reservation(summary_controller, monkeypatch):
    record = _failed_summary_record()
    await summary_controller._save_transcript_to_db_async(record, require_success=True)
    entered = asyncio.Event()

    async def blocked_read(_identifier):
        entered.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(summary_controller, "transcript_view", blocked_read)
        task = asyncio.create_task(summary_controller.summarize_transcript(record.id))
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    provider = AsyncMock(return_value="One result")
    monkeypatch.setattr(summarization, "summarize_text", provider)
    assert (await summary_controller.summarize_transcript(record.id)).kind == "completed"
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_overlapping_summary_requests_do_not_both_call_provider_during_detail_read(
    summary_controller, monkeypatch
):
    controller = summary_controller
    record = _failed_summary_record()
    await controller._save_transcript_to_db_async(record, require_success=True)
    first_read = asyncio.Event()
    release = asyncio.Event()
    original_view = controller.transcript_view
    provider = AsyncMock(return_value="One result")
    monkeypatch.setattr(summarization, "summarize_text", provider)

    async def delayed_read(identifier):
        view = await original_view(identifier)
        if not first_read.is_set():
            first_read.set()
            await release.wait()
        return view

    monkeypatch.setattr(controller, "transcript_view", delayed_read)
    first = asyncio.create_task(controller.summarize_transcript(record.id))
    try:
        await asyncio.wait_for(first_read.wait(), 5)
        other = await asyncio.wait_for(controller.summarize_transcript(record.id), 5)
    finally:
        release.set()
        result = await first
    assert provider.await_count == 1
    assert result.kind == "completed" and other.kind == "already_running"
    assert (await original_view(record.id)).summary == "One result"


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True], ids=["completed", "cancelled"])
async def test_old_summary_cleanup_preserves_replacement_task(summary_controller, monkeypatch, cancelled):
    controller = summary_controller
    record = _failed_summary_record()
    controller._add_to_history(record)
    await controller._save_transcript_to_db_async(record, require_success=True)
    provider_started = asyncio.Event()
    release_provider = asyncio.Event()

    async def summarize(*_args, **_kwargs):
        provider_started.set()
        await release_provider.wait()
        return "Summary"

    monkeypatch.setattr(summarization, "summarize_text", summarize)
    owner = asyncio.create_task(controller.summarize_transcript(record.id))
    replacement = asyncio.create_task(asyncio.Event().wait())
    try:
        await asyncio.wait_for(provider_started.wait(), 10)
        assert controller._summary_tasks[record.id] is owner
        controller._summary_tasks[record.id] = replacement
        if cancelled:
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
        else:
            release_provider.set()
            assert (await owner).kind == "completed"
        assert controller._summary_tasks[record.id] is replacement
        assert not replacement.done()
    finally:
        owner.cancel()
        replacement.cancel()
        await asyncio.gather(owner, replacement, return_exceptions=True)


@pytest.mark.asyncio
async def test_summary_retry_uses_durable_transcript_and_rejects_duplicate_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    controller = ScriberWebController(
        asyncio.get_running_loop(),
        job_store=JobStore(db_path=tmp_path / "jobs.db"),
    )
    record = _failed_summary_record()
    controller._add_to_history(record)
    started = asyncio.Event()
    release = asyncio.Event()
    captured: dict[str, str] = {}

    async def summarize(content: str, model: str, *, duration: str | None = None) -> str:
        captured.update(content=content, model=model, duration=duration or "")
        started.set()
        await release.wait()
        return "<section><h2>Summary</h2><p>Recovered from the saved transcript.</p></section>"

    save_state = AsyncMock()
    broadcast = AsyncMock()
    monkeypatch.setattr("src.summarization.summarize_text", summarize)
    monkeypatch.setattr(controller, "_save_transcript_summary_state_async", save_state)
    monkeypatch.setattr(controller, "_broadcast_history_updated", broadcast)

    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        first_request = asyncio.create_task(client.post(f"/api/transcripts/{record.id}/summarize"))
        await asyncio.wait_for(started.wait(), timeout=5.0)

        duplicate = await client.post(f"/api/transcripts/{record.id}/summarize")
        duplicate_payload = await duplicate.json()
        assert duplicate.status == 409
        assert duplicate_payload == {"message": "A summary is already running for this transcript"}

        release.set()
        response = await first_request
        payload = await response.json()
        await asyncio.sleep(0)
    finally:
        release.set()
        await client.close()

    assert response.status == 200
    assert payload == {
        "success": True,
        "summary": "<section><h2>Summary</h2><p>Recovered from the saved transcript.</p></section>",
        "summaryFormat": "html",
    }
    assert captured["content"] == record.content
    assert captured["duration"] == "08:49"
    assert record.status == "completed"
    assert record.summary_status == "completed"
    assert record.summary_error == ""
    assert record.summary_format == "html"
    assert record.id not in controller._summary_tasks
    reasons = [call.kwargs["reason"] for call in broadcast.await_args_list]
    assert reasons == ["summary_pending", "summary_completed"]
    assert save_state.await_count == 2


@pytest.mark.asyncio
async def test_summary_retry_failure_keeps_transcript_completed_and_persists_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    controller = ScriberWebController(
        asyncio.get_running_loop(),
        job_store=JobStore(db_path=tmp_path / "jobs.db"),
    )
    record = _failed_summary_record()
    controller._add_to_history(record)

    async def fail_summary(*_args, **_kwargs) -> str:
        raise RuntimeError("summary provider timed out")

    save_state = AsyncMock()
    broadcast = AsyncMock()
    monkeypatch.setattr("src.summarization.summarize_text", fail_summary)
    monkeypatch.setattr(controller, "_save_transcript_summary_state_async", save_state)
    monkeypatch.setattr(controller, "_broadcast_history_updated", broadcast)

    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(f"/api/transcripts/{record.id}/summarize")
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 500
    assert payload == {"message": "Could not create the summary. Please try again."}
    assert record.status == "completed"
    assert record.content.startswith("This durable transcript")
    assert record.summary_status == "failed"
    assert record.summary_error == "Could not create the summary. Please try again."
    assert "provider timed out" not in payload["message"]
    assert record.summary == "## Previous summary"
    assert record.summary_format == "markdown"
    reasons = [call.kwargs["reason"] for call in broadcast.await_args_list]
    assert reasons == ["summary_pending", "summary_failed"]
    assert save_state.await_count == 2


@pytest.mark.asyncio
async def test_summary_retry_rejects_retired_meta_model_without_sending_the_transcript(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    controller = ScriberWebController(
        asyncio.get_running_loop(),
        job_store=JobStore(db_path=tmp_path / "jobs.db"),
    )
    record = _failed_summary_record()
    controller._add_to_history(record)
    monkeypatch.setattr(summarization.Config, "SUMMARIZATION_MODEL", "muse-spark-1.3-contributor")
    monkeypatch.setattr(summarization.Config, "OPENROUTER_API_KEY", "openrouter-test-key")
    monkeypatch.setenv("SCRIBER_SUMMARY_FALLBACK_TO_OPENROUTER", "1")
    meta = AsyncMock()
    fallback = AsyncMock()
    monkeypatch.setattr(summarization, "_summarize_meta", meta)
    monkeypatch.setattr(summarization, "_summarize_openrouter", fallback)
    save_state = AsyncMock()
    broadcast = AsyncMock()
    monkeypatch.setattr(controller, "_save_transcript_summary_state_async", save_state)
    monkeypatch.setattr(controller, "_broadcast_history_updated", broadcast)

    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        response = await client.post(f"/api/transcripts/{record.id}/summarize")
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 400
    meta.assert_not_awaited()
    fallback.assert_not_awaited()
    assert payload == {"message": "Unsupported Meta model. Choose a supported model in Settings."}
    assert record.summary_status == "failed"
    assert record.summary_error == payload["message"]
    assert record.status == "completed"
    assert record.content.startswith("This durable transcript")
    assert record.summary == "## Previous summary"
    assert [call.kwargs["reason"] for call in broadcast.await_args_list] == ["summary_pending", "summary_failed"]
    assert save_state.await_count == 2


@pytest.mark.asyncio
async def test_rejected_answer_leaves_no_preview(summary_controller, monkeypatch):
    queued: list[dict] = []
    monkeypatch.setattr(summary_controller, "_enqueue_control_broadcast", queued.append)
    summary_controller._client_count = 1

    show = summary_controller._summary_preview_publisher("t1")
    show("")
    assert queued == []  # Nothing was shown yet.
    show("<h2>Rejected")
    show("")
    show("<h2>Second")  # The new attempt does not wait for the interval of the old one.
    assert [event["html"] for event in queued] == ["<h2>Rejected", "", "<h2>Second"]

    summary_controller._pending_control_payloads["summary_preview:t1"] = queued[-1]
    summary_controller._pending_control_payloads["summary_preview:t2"] = {}
    summary_controller._summary_preview_publisher("t1")
    assert "summary_preview:t1" not in summary_controller._pending_control_payloads
    assert "summary_preview:t2" in summary_controller._pending_control_payloads


@pytest.mark.asyncio
async def test_open_window_sees_the_summary_grow(summary_controller, monkeypatch):
    record = _failed_summary_record()
    summary_controller._add_to_history(record)
    database.save_transcript(record)
    sent: list[dict] = []

    async def broadcast(payload):
        validate_event_payload(payload)
        sent.append(payload)

    monkeypatch.setattr(summary_controller, "broadcast", broadcast)
    monkeypatch.setattr(web_api_settings_transcripts, "_SUMMARY_PREVIEW_INTERVAL_SECONDS", 0.05)

    async def summarize(*_args, **_kwargs):
        show = summarization._summary_preview.get()
        show("")
        show("<h2>Title</h2><p>Fir")  # No window is open yet.
        summary_controller._client_count = 1
        show("<h2>Title</h2><p>First")
        show("<h2>Title</h2><p>First, too soon")
        await asyncio.sleep(0.1)
        show("<h2>Title</h2><p>First and second")
        await asyncio.sleep(0.1)
        show("<h2>Title</h2><p>Outdated once the summary is stored")
        return "<section><h2>Title</h2><p>First and second.</p></section>"

    monkeypatch.setattr(summarization, "summarize_text", summarize)
    # Keep the last preview queued until the summary is complete.
    drain = summary_controller._drain_control_broadcasts

    async def slow_drain():
        if len(sent) > 2 and any("second" in event.get("html", "") for event in sent):
            while summary_controller._summary_running(record.id):
                await asyncio.sleep(0.01)
        await drain()

    monkeypatch.setattr(summary_controller, "_drain_control_broadcasts", slow_drain)
    outcome = await summary_controller.summarize_transcript(record.id)
    await asyncio.sleep(0.05)

    assert outcome.kind == "completed"
    # A stored summary ends the preview, whatever is still queued.
    previews = [event for event in sent if event["type"] == "summary_preview"]
    assert [event["html"] for event in previews] == [
        "<h2>Title</h2><p>First",
        "<h2>Title</h2><p>First and second",
    ]
    assert {event["transcriptId"] for event in previews} == {record.id}
    assert summarization._summary_preview.get() is None
