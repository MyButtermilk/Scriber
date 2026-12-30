import asyncio
import sqlite3
import threading
from contextlib import AsyncExitStack
from datetime import datetime
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from src import database, summarization, web_api, web_api_settings_transcripts
from src.core.ws_contracts import validate_event_payload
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
async def summary_controller(controller_database, offline_audio_inventory, monkeypatch):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    assert controller_database == database._DB_PATH
    assert not database._all_connections
    controller = ScriberWebController(asyncio.get_running_loop())
    async with AsyncExitStack() as cleanup:
        cleanup.callback(controller.close_persistence_stores)
        cleanup.callback(controller.shutdown)
        cleanup.push_async_callback(controller.drain_background_tasks_for_shutdown, timeout_seconds=1)
        yield controller
    assert not database._all_connections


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
    assert view.created_at == record.created_at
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
async def test_late_summary_cannot_overwrite_previous_text_or_cancel_next_call(
    summary_controller, monkeypatch, in_history
):
    controller = summary_controller
    record = _failed_summary_record()
    previous = record.summary
    await controller._save_transcript_to_db_async(record, require_success=True)
    if in_history:
        controller._add_to_history(record)
    broadcast = AsyncMock()
    monkeypatch.setattr(controller, "_broadcast_history_updated", broadcast)
    previews = AsyncMock()
    monkeypatch.setattr(controller, "broadcast", previews)
    monkeypatch.setattr(controller, "_client_count", 1)
    started = asyncio.Event()

    async def summarize(*_args, **_kwargs):
        show = summarization._summary_preview.get()
        if started.is_set():
            show("<h2>Second preview")
            await controller._drain_control_broadcasts()
            return "Explicit second summary"
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            show("<h2>Late first preview")
            await controller._drain_control_broadcasts()
            return "Late first result"

    async def reuse_owner():
        with pytest.raises(asyncio.CancelledError):
            await controller.summarize_transcript(record.id)
        assert record.id not in controller._summary_tasks
        persisted = database.get_transcript(record.id)
        assert persisted["summary"] == previous
        assert persisted["summaryError"] == "Summary canceled"
        assert (await controller.transcript_view(record.id)).summary == previous
        # A long-lived caller can handle cancellation without uncancel().
        assert asyncio.current_task().cancelling() == 1
        return await controller.summarize_transcript(record.id)

    monkeypatch.setattr(summarization, "summarize_text", summarize)
    owner = asyncio.create_task(reuse_owner())
    try:
        await asyncio.wait_for(started.wait(), 5)
        owner.cancel()
        outcome = await asyncio.wait_for(owner, 5)
        assert outcome.kind == "completed" and outcome.summary == "Explicit second summary"
        assert database.get_transcript(record.id)["summary"] == outcome.summary
        assert [call.args[0]["html"] for call in previews.await_args_list] == ["<h2>Second preview"]
        assert [call.kwargs["reason"] for call in broadcast.await_args_list] == [
            "summary_pending",
            "summary_canceled",
            "summary_pending",
            "summary_completed",
        ]
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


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


@pytest.fixture
def retry_history(summary_controller, monkeypatch):
    """Observe the committed SQLite state at each history notification."""
    record = _failed_summary_record()
    database.save_transcript(record)
    summary_controller._add_to_history(record)
    updates = []

    async def observe_update(*, reason, **_kwargs):
        stored = database.get_transcript_or_raise(record.id)
        updates.append((reason, stored["summaryStatus"] if stored else None))

    monkeypatch.setattr(summary_controller, "_broadcast_history_updated", observe_update)
    return summary_controller, record, updates


def _assert_saved_retry(record: TranscriptRecord, *, step: str = "Completed") -> None:
    stored = database.get_transcript_or_raise(record.id)
    assert stored is not None
    assert stored["status"] == record.status == "completed"
    assert stored["step"] == record.step == step
    assert stored["content"] == record.content
    assert stored["summary"] == record.summary
    assert stored["summaryFormat"] == record.summary_format
    assert stored["summaryStatus"] == record.summary_status
    assert stored["summaryError"] == record.summary_error
    assert stored["summaryUpdatedAt"] == record.summary_updated_at


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False], ids=["live", "detached"])
@pytest.mark.parametrize("ack", ["lost", "false", "database_error"])
async def test_manual_retry_confirms_a_committed_result_without_replaying(retry_history, monkeypatch, live, ack):
    controller, record, updates = retry_history
    if not live:
        controller._remove_from_history(record.id)
    html = "<section><h2>Recovered</h2><p>Saved before acknowledgement.</p></section>"
    provider = AsyncMock(return_value=html)
    monkeypatch.setattr(summarization, "summarize_text", provider)
    write = database.update_transcript_summary_state
    writes = []

    def lose_ack(*args, **kwargs):
        updated = write(*args, **kwargs)
        if updated:
            writes.append(kwargs["status"])
            if kwargs["status"] == "completed":
                if ack == "false":
                    return False
                if ack == "database_error":
                    raise sqlite3.DatabaseError("synthetic post-commit error")
                raise sqlite3.OperationalError("lost confirmation")
        return updated

    monkeypatch.setattr(database, "update_transcript_summary_state", lose_ack)
    async with TestClient(TestServer(web_api.create_app(controller))) as client:
        response = await client.post(f"/api/transcripts/{record.id}/summarize")
        assert response.status == 200
        assert await response.json() == {"success": True, "summary": html, "summaryFormat": "html"}
    assert writes == ["pending", "completed"]
    assert updates == [("summary_pending", "pending"), ("summary_completed", "completed")]
    assert not controller._summary_running(record.id)
    provider.assert_awaited_once()
    assert (await controller.transcript_view(record.id)).summary == html
    if live:
        _assert_saved_retry(record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "expected_kind"),
    [
        ("delete", "not_found"),
        ("newer", "already_running"),
        ("same-revision", "already_running"),
        ("same-text", "already_running"),
        ("format", "already_running"),
        ("unreadable", "failed"),
    ],
)
async def test_manual_retry_never_accepts_a_missing_or_mismatched_confirmation(
    retry_history, monkeypatch, change, expected_kind
):
    controller, record, updates = retry_history
    provider = AsyncMock(return_value="The generated answer")
    monkeypatch.setattr(summarization, "summarize_text", provider)
    write = database.update_transcript_summary_state
    read = database.get_transcript_or_raise
    lost = False

    def concurrent_change(identifier, **kwargs):
        nonlocal lost
        updated = write(identifier, **kwargs)
        if updated and kwargs["status"] == "completed" and not lost:
            lost = True
            if change == "delete":
                assert database.delete_transcript(identifier)
            elif change != "unreadable":
                assert write(
                    identifier,
                    status="completed",
                    summary="The generated answer" if change in {"same-text", "format"} else "Another answer",
                    summary_format="markdown" if change == "format" else "html",
                    step="Completed",
                    revision=kwargs["revision"] if change in {"same-revision", "format"} else "newer",
                )
            raise sqlite3.OperationalError("lost confirmation")
        return updated

    def read_back(identifier):
        if lost and change == "unreadable":
            raise sqlite3.OperationalError("history unavailable")
        return read(identifier)

    with monkeypatch.context() as patch:
        patch.setattr(database, "update_transcript_summary_state", concurrent_change)
        patch.setattr(database, "get_transcript_or_raise", read_back)
        outcome = await controller.summarize_transcript(record.id)
    assert lost and outcome.kind == expected_kind
    assert updates == [("summary_pending", "pending")]
    provider.assert_awaited_once()
    view = await controller.transcript_view(record.id)
    if change == "delete":
        assert view is None and read(record.id) is None
    else:
        expected = "Another answer" if change in {"newer", "same-revision"} else "The generated answer"
        assert view.summary == read(record.id)["summary"] == expected
        assert view.summary_format == ("markdown" if change == "format" else "html")
        assert view.summary_status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["saved", "lost-ack", "rejected"])
async def test_manual_storage_failure_preserves_previous_summary_and_committed_marker(
    retry_history, monkeypatch, marker
):
    controller, record, updates = retry_history
    write = database.update_transcript_summary_state
    provider = AsyncMock(return_value="Rejected replacement")
    monkeypatch.setattr(summarization, "summarize_text", provider)

    def reject_result(*args, **kwargs):
        status = kwargs["status"]
        if status == "completed" or (status == "failed" and marker == "rejected"):
            raise sqlite3.DatabaseError("synthetic private storage error")
        updated = write(*args, **kwargs)
        if status == "failed" and marker == "lost-ack":
            raise sqlite3.OperationalError("lost marker acknowledgement")
        return updated

    monkeypatch.setattr(database, "update_transcript_summary_state", reject_result)
    outcome = await controller.summarize_transcript(record.id)
    assert outcome.kind == "failed" and "private" not in outcome.message
    provider.assert_awaited_once()
    assert not controller._summary_running(record.id)
    assert record.summary == "## Previous summary" and record.summary_format == "markdown"
    assert record.summary_status == ("pending" if marker == "rejected" else "failed")
    assert "private" not in record.summary_error
    expected = [("summary_pending", "pending")]
    if marker != "rejected":
        expected.append(("summary_failed", "failed"))
    assert updates == expected
    _assert_saved_retry(record, step="Summarizing..." if marker == "rejected" else "Completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("delete", [False, True])
async def test_manual_confirmation_stays_reserved_through_cancellation_and_failed_delete(
    retry_history, monkeypatch, delete
):
    controller, record, updates = retry_history
    loop = asyncio.get_running_loop()
    checking, release = asyncio.Event(), threading.Event()
    write = database.update_transcript_summary_state
    read = database.get_transcript_or_raise
    provider = AsyncMock(return_value="Saved before cancellation")
    lost = False

    def lose_ack(*args, **kwargs):
        nonlocal lost
        updated = write(*args, **kwargs)
        if updated and kwargs["status"] == "completed":
            lost = True
            raise sqlite3.OperationalError("lost confirmation")
        return updated

    def hold_confirmation(identifier):
        if lost and not release.is_set():
            loop.call_soon_threadsafe(checking.set)
            assert release.wait(10)
        return read(identifier)

    monkeypatch.setattr(database, "update_transcript_summary_state", lose_ack)
    monkeypatch.setattr(database, "get_transcript_or_raise", hold_confirmation)
    monkeypatch.setattr(summarization, "summarize_text", provider)
    monkeypatch.setattr(controller, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(controller._job_store, "get_by_transcript_id", Mock(side_effect=sqlite3.OperationalError()))
    owner = asyncio.create_task(controller.summarize_transcript(record.id))
    try:
        await asyncio.wait_for(checking.wait(), 5)
        if delete:
            deletion = asyncio.create_task(controller.delete_transcript_record(record.id))
        else:
            owner.cancel()
        await asyncio.sleep(0)
        owner.cancel()
        await asyncio.sleep(0)
        assert controller._summary_running(record.id)
        duplicate = await controller.summarize_transcript(record.id)
        assert duplicate.kind == ("not_found" if delete else "already_running")
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(owner, return_exceptions=True), 5)
    if delete:
        assert (await asyncio.wait_for(deletion, 5))[0] == "persistence_error"
    assert owner.cancelled() and not controller._summary_running(record.id)
    assert not any(reason == "summary_failed" for reason, _ in updates)
    provider.assert_awaited_once()
    assert (await controller.transcript_view(record.id)).summary == "Saved before cancellation"
    _assert_saved_retry(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded", [False, True])
async def test_lost_manual_claim_acknowledgement_cannot_replace_a_newer_result(retry_history, monkeypatch, superseded):
    controller, record, updates = retry_history
    write = database.update_transcript_summary_state
    provider = AsyncMock(return_value="Requested answer")
    monkeypatch.setattr(summarization, "summarize_text", provider)
    claims = []

    def after_claim(identifier, **kwargs):
        updated = write(identifier, **kwargs)
        if updated and kwargs["status"] == "pending":
            claims.append(kwargs["revision"])
            if len(claims) == 1:
                if superseded:
                    assert write(identifier, status="completed", summary="Newer answer", step="Completed")
                raise sqlite3.OperationalError("lost claim acknowledgement")
        return updated

    monkeypatch.setattr(database, "update_transcript_summary_state", after_claim)
    outcome = await controller.summarize_transcript(record.id)
    assert len(claims) == 1
    if superseded:
        provider.assert_not_awaited()
        assert outcome.kind == "already_running" and not updates
        assert (await controller.transcript_view(record.id)).summary == "Newer answer"
    else:
        provider.assert_awaited_once()
        assert outcome.kind == "completed"
        _assert_saved_retry(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_via_api", [True, False], ids=["api", "stale-cache"])
async def test_summary_retry_does_not_restore_a_deleted_row_from_history(retry_history, monkeypatch, delete_via_api):
    controller, record, updates = retry_history
    provider = AsyncMock(return_value="Unexpected summary")
    monkeypatch.setattr(summarization, "summarize_text", provider)
    path = f"/api/transcripts/{record.id}"

    async with TestClient(TestServer(web_api.create_app(controller))) as client:
        if delete_via_api:
            assert (await client.delete(path)).status == 200
            updates.clear()
        else:
            # A different writer removed the row without notifying this controller.
            assert database.delete_transcript(record.id)
            assert controller._get_history_record(record.id) is record

        response = await client.post(f"{path}/summarize")
        assert response.status == 404
        assert await response.json() == {"message": "Transcript not found"}
        if delete_via_api:
            assert (await client.get(path)).status == 404

    provider.assert_not_awaited()
    assert updates == []
    assert database.get_transcript_or_raise(record.id) is None
    assert record.id not in controller._summary_tasks


@pytest.mark.asyncio
async def test_summary_retry_uses_durable_transcript_and_rejects_duplicate_request(
    monkeypatch: pytest.MonkeyPatch,
    retry_history,
):
    controller, record, updates = retry_history
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[tuple[str, str | None]] = []

    async def summarize(content: str, model: str, *, duration: str | None = None) -> str:
        calls.append((content, duration))
        started.set()
        await release.wait()
        return "<section><h2>Summary</h2><p>Recovered from the saved transcript.</p></section>"

    monkeypatch.setattr("src.summarization.summarize_text", summarize)
    async with TestClient(TestServer(web_api.create_app(controller))) as client:
        first_request = asyncio.create_task(client.post(f"/api/transcripts/{record.id}/summarize"))
        provider_started = asyncio.create_task(started.wait())
        try:
            done, _ = await asyncio.wait(
                (first_request, provider_started), timeout=5, return_when=asyncio.FIRST_COMPLETED
            )
            if first_request in done:
                pytest.fail(f"Summary request ended before provider entry with HTTP {first_request.result().status}")
            assert provider_started in done
            assert updates == [("summary_pending", "pending")]
            duplicate = await asyncio.wait_for(client.post(f"/api/transcripts/{record.id}/summarize"), timeout=5)
            assert duplicate.status == 409
            assert await duplicate.json() == {"message": "A summary is already running for this transcript"}
        finally:
            release.set()
            provider_started.cancel()
            await asyncio.gather(provider_started, return_exceptions=True)
            response = await asyncio.wait_for(first_request, timeout=10)
        payload = await response.json()

    assert response.status == 200
    assert payload == {
        "success": True,
        "summary": "<section><h2>Summary</h2><p>Recovered from the saved transcript.</p></section>",
        "summaryFormat": "html",
    }
    assert calls == [(record.content, "08:49")]
    assert record.status == "completed"
    assert record.summary == payload["summary"]
    assert record.summary_status == "completed"
    assert record.summary_error == ""
    assert record.summary_format == "html"
    assert record.id not in controller._summary_tasks
    assert updates == [("summary_pending", "pending"), ("summary_completed", "completed")]
    _assert_saved_retry(record)


@pytest.mark.asyncio
async def test_summary_retry_failure_keeps_transcript_completed_and_persists_error(
    monkeypatch: pytest.MonkeyPatch,
    retry_history,
):
    controller, record, updates = retry_history

    async def fail_summary(*_args, **_kwargs) -> str:
        raise RuntimeError("summary provider timed out")

    monkeypatch.setattr("src.summarization.summarize_text", fail_summary)
    async with TestClient(TestServer(web_api.create_app(controller))) as client:
        response = await client.post(f"/api/transcripts/{record.id}/summarize")
        payload = await response.json()

    assert response.status == 500
    assert payload == {"message": "Could not create the summary. Please try again."}
    assert record.status == "completed"
    assert record.content.startswith("This durable transcript")
    assert record.summary_status == "failed"
    assert record.summary_error == "Could not create the summary. Please try again."
    assert "provider timed out" not in payload["message"]
    assert record.summary == "## Previous summary"
    assert record.summary_format == "markdown"
    assert updates == [("summary_pending", "pending"), ("summary_failed", "failed")]
    _assert_saved_retry(record)


@pytest.mark.asyncio
async def test_summary_retry_rejects_retired_meta_model_without_sending_the_transcript(
    monkeypatch: pytest.MonkeyPatch,
    retry_history,
):
    controller, record, updates = retry_history
    monkeypatch.setattr(summarization.Config, "SUMMARIZATION_MODEL", "muse-spark-1.3-contributor")
    monkeypatch.setattr(summarization.Config, "OPENROUTER_API_KEY", "openrouter-test-key")
    monkeypatch.setenv("SCRIBER_SUMMARY_FALLBACK_TO_OPENROUTER", "1")
    meta = AsyncMock()
    fallback = AsyncMock()
    monkeypatch.setattr(summarization, "_summarize_meta", meta)
    monkeypatch.setattr(summarization, "_summarize_openrouter", fallback)
    async with TestClient(TestServer(web_api.create_app(controller))) as client:
        response = await client.post(f"/api/transcripts/{record.id}/summarize")
        payload = await response.json()

    assert response.status == 400
    meta.assert_not_awaited()
    fallback.assert_not_awaited()
    assert payload == {"message": "Unsupported Meta model. Choose a supported model in Settings."}
    assert record.summary_status == "failed"
    assert record.summary_error == payload["message"]
    assert record.status == "completed"
    assert record.content.startswith("This durable transcript")
    assert record.summary == "## Previous summary"
    assert updates == [("summary_pending", "pending"), ("summary_failed", "failed")]
    _assert_saved_retry(record)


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
async def test_a_retained_preview_cannot_publish_into_the_next_summary(summary_controller, monkeypatch):
    record = _failed_summary_record()
    database.save_transcript(record)
    callbacks = []
    sent = []
    monkeypatch.setattr(summary_controller, "_client_count", 1)
    monkeypatch.setattr(summary_controller, "_enqueue_control_broadcast", sent.append)

    async def summarize(*_args, **_kwargs):
        show = summarization._summary_preview.get()
        if callbacks:
            callbacks[0]("<h2>Previous provider task")
            show("<h2>Current preview")
        callbacks.append(show)
        return "Summary"

    monkeypatch.setattr(summarization, "summarize_text", summarize)
    for _ in range(2):
        result = await summary_controller.summarize_transcript(record.id)
        assert result.kind == "completed"
    assert [event["html"] for event in sent if event["type"] == "summary_preview"] == ["<h2>Current preview"]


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
