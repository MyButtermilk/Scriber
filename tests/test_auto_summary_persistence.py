"""Automatic File/YouTube summaries must agree with the committed transcript."""

import asyncio
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from unittest.mock import AsyncMock, Mock

import pytest

from src import database, summarization, web_api

pytestmark = pytest.mark.asyncio

CONTENT = "The already paid transcript must survive summary storage errors."
GENERATED = "<section><h2>Automatic</h2><p>Unconfirmedresult</p></section>"
RETRY = "<section><h2>Manual</h2><p>Explicitretry</p></section>"


@pytest.fixture(autouse=True)
def isolate(controller_database, offline_audio_inventory, monkeypatch):
    monkeypatch.setattr(web_api.ScriberWebController, "_schedule_idle_mic_prewarm", lambda *a, **kw: None)
    monkeypatch.setattr(web_api.ScriberWebController, "_start_mic_watchdog", lambda *a, **kw: None)
    monkeypatch.setattr(web_api.Config, "AUTO_SUMMARIZE", True)
    monkeypatch.setattr(web_api.Config, "SUMMARIZATION_MODEL", "synthetic")
    monkeypatch.setattr(web_api, "_TRANSCRIPT_PERSIST_RETRY_DELAYS", (0, 0, 0))
    monkeypatch.setattr(summarization, "summarize_text", AsyncMock(return_value=GENERATED))


@asynccontextmanager
async def _controller():
    ctl = web_api.ScriberWebController(asyncio.get_running_loop())
    ctl._broadcast_history_updated = AsyncMock()
    try:
        yield ctl
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        ctl.shutdown()
        ctl.close_persistence_stores()


def _record(workflow="file"):
    return web_api.TranscriptRecord(
        id="synthetic-summary",
        title="Synthetic media",
        date="Today",
        duration="02:00",
        status="processing",
        type=workflow,
        language="en",
        content=CONTENT,
    )


async def _complete(ctl, record):
    ctl._add_to_history(record)
    await ctl._complete_media_content(record, workflow=record.type, provider="synthetic", content=CONTENT, started_at=0)
    assert not ctl._summary_running(record.id)


def _reasons(ctl):
    return [call.kwargs["reason"] for call in ctl._broadcast_history_updated.await_args_list]


@pytest.mark.parametrize("workflow", ["file", "youtube"])
@pytest.mark.parametrize("failed_marker", [False, True])
async def test_rejected_summary_does_not_leak_or_replay_after_restart(workflow, failed_marker):
    record = _record(workflow)
    async with _controller() as ctl:
        database.save_transcript(record)
        with closing(sqlite3.connect(database._DB_PATH)) as db, db:
            db.execute(
                """CREATE TRIGGER reject_result BEFORE UPDATE OF summary ON transcripts
                   WHEN NEW.summary <> '' BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"""
            )
            if failed_marker:
                db.execute(
                    """CREATE TRIGGER reject_marker BEFORE UPDATE OF summary_status ON transcripts
                       WHEN NEW.summary_status = 'failed' BEGIN SELECT RAISE(ABORT, 'marker unavailable'); END"""
                )
        await _complete(ctl, record)
        stored = database.get_transcript_or_raise(record.id)
        expected = "pending" if failed_marker else "failed"
        assert stored["status"] == "completed" and stored["content"] == CONTENT
        assert (stored["summaryStatus"], stored["summary"]) == (expected, "")
        assert record.summary == ""
        detail = await ctl.get_transcript(record.id)
        assert (detail["summaryStatus"], detail["summary"], detail["summaryFormat"]) == (expected, "", "markdown")
        assert detail["summaryUpdatedAt"] == stored["summaryUpdatedAt"]
        status = await ctl.transcript_status(record.id)
        assert status["summaryLength"] == 0
        item = (await ctl.list_transcripts())["items"][0]
        for projection in (detail, status, item):
            assert projection["summaryStatus"] == expected
            assert not projection.get("summaryRunning") and "progress" not in projection
        assert "summary_completed" not in _reasons(ctl)
        assert ("summary_failed" in _reasons(ctl)) is not failed_marker
        assert database.search_transcript_metadata("Unconfirmedresult")["total"] == 0
        summarization.summarize_text.assert_awaited_once()

    with closing(sqlite3.connect(database._DB_PATH)) as db, db:
        db.execute("DROP TRIGGER reject_result")
        db.execute("DROP TRIGGER IF EXISTS reject_marker")
    async with _controller() as restarted:
        view = await restarted.transcript_view(record.id)
        assert view.summary_status == expected and not view.summary_running
        # A stale runner can repeat terminal publication after recovery. Only
        # an explicit request may spend a second summary call.
        await _complete(restarted, _record(workflow))
        summarization.summarize_text.assert_awaited_once()
        assert (await restarted.transcript_view(record.id)).summary_status == expected
        summarization.summarize_text.return_value = RETRY
        assert (await restarted.summarize_transcript(record.id)).kind == "completed"
        assert summarization.summarize_text.await_count == 2
        stored = database.get_transcript_or_raise(record.id)
        assert (stored["content"], stored["summaryStatus"], stored["summary"]) == (CONTENT, "completed", RETRY)
        assert database.search_transcript_metadata("Explicitretry")["total"] == 1


@pytest.mark.parametrize(
    ("phase", "report"),
    [("pending", "raise"), ("completed", "raise"), ("completed", "false"), ("failed", "raise"), ("failed", "false")],
)
async def test_lost_commit_acknowledgement_preserves_saved_result(monkeypatch, phase, report):
    record = _record("youtube")
    write = database.update_transcript_summary_state
    writes = []
    if phase == "failed":
        summarization.summarize_text.side_effect = RuntimeError("Synthetic rejection")
    outcome, result = ("failed", "") if phase == "failed" else ("completed", GENERATED)

    def lose_ack(*args, **kwargs):
        updated = write(*args, **kwargs)
        if updated:
            writes.append(kwargs["status"])
            if kwargs["status"] == phase:
                if report == "false":
                    return False
                raise sqlite3.OperationalError("lost acknowledgement after commit")
        return updated

    monkeypatch.setattr(database, "update_transcript_summary_state", lose_ack)
    async with _controller() as ctl:
        database.save_transcript(record)
        await _complete(ctl, record)
        stored = database.get_transcript_or_raise(record.id)
        assert (stored["summaryStatus"], stored["summary"]) == (outcome, result)
        assert (record.summary_status, record.summary) == (outcome, result)
        assert record.summary_updated_at == stored["summaryUpdatedAt"]
        assert writes == ["pending", outcome]
        assert _reasons(ctl) == ["transcript_completed", "summary_pending", f"summary_{outcome}"]
        await _complete(ctl, _record("youtube"))
        summarization.summarize_text.assert_awaited_once()
        assert (await ctl.transcript_view(record.id)).summary == result


@pytest.mark.parametrize("applied", [False, True])
async def test_unconfirmed_admission_cannot_authorize_generation(monkeypatch, applied):
    record = _record()
    write = database.update_transcript_summary_state

    def reject_claim(*args, **kwargs):
        if applied:
            write(*args, **kwargs)
        return False

    async with _controller() as ctl:
        database.save_transcript(record)
        with monkeypatch.context() as patch:
            patch.setattr(database, "update_transcript_summary_state", reject_claim)
            await _complete(ctl, record)
        summarization.summarize_text.assert_not_awaited()
        assert _reasons(ctl) == ["transcript_completed"]
        view = await ctl.transcript_view(record.id)
        assert view.summary_status == ("pending" if applied else "idle")
        assert not view.summary_running
        assert (await ctl.summarize_transcript(record.id)).kind == "completed"
        summarization.summarize_text.assert_awaited_once()


@pytest.mark.parametrize("empty", [None, "   "])
async def test_empty_provider_result_cannot_create_a_second_claim_or_complete(empty):
    record = _record()
    summarization.summarize_text.return_value = empty
    async with _controller() as ctl:
        database.save_transcript(record)
        await _complete(ctl, record)
        stored = database.get_transcript_or_raise(record.id)
        assert stored["summaryStatus"] == "failed" and stored["summary"] == ""
        assert _reasons(ctl) == ["transcript_completed", "summary_pending", "summary_failed"]
        summarization.summarize_text.assert_awaited_once()


@pytest.mark.parametrize("committed", [False, True])
async def test_unreadable_commit_is_never_guessed_or_overwritten(monkeypatch, committed):
    record = _record()
    write = database.update_transcript_summary_state

    def unknown(*args, **kwargs):
        if kwargs["status"] == "pending":
            return write(*args, **kwargs)
        if committed or kwargs["status"] == "failed":
            write(*args, **kwargs)
        raise sqlite3.OperationalError("uncertain result")

    def unreadable(*_args):
        raise sqlite3.OperationalError("cannot read")

    async with _controller() as ctl:
        database.save_transcript(record)
        with monkeypatch.context() as patch:
            patch.setattr(database, "update_transcript_summary_state", unknown)
            patch.setattr(database, "get_transcript_or_raise", unreadable)
            await _complete(ctl, record)
            assert record.summary == ""
            assert _reasons(ctl) == ["transcript_completed", "summary_pending"]
        view = await ctl.transcript_view(record.id)
        expected = ("completed", GENERATED) if committed else ("pending", "")
        assert (view.summary_status, view.summary) == expected
        assert not view.summary_running
        await _complete(ctl, _record())
        summarization.summarize_text.assert_awaited_once()


async def test_busy_write_and_broken_notification_cannot_repeat_or_undo_generation(monkeypatch):
    record = _record()
    write = database.update_transcript_summary_state
    attempts = []

    def busy_once(*args, **kwargs):
        if kwargs["status"] == "completed":
            attempts.append(kwargs["revision"])
            if len(attempts) == 1:
                raise sqlite3.OperationalError("busy")
        return write(*args, **kwargs)

    monkeypatch.setattr(database, "update_transcript_summary_state", busy_once)
    async with _controller() as ctl:
        database.save_transcript(record)
        read = Mock(wraps=database.get_transcript_or_raise)
        rewrite = Mock(wraps=database.save_transcript)
        monkeypatch.setattr(database, "get_transcript_or_raise", read)
        monkeypatch.setattr(database, "save_transcript", rewrite)
        ctl._broadcast_history_updated.side_effect = [None, None, OSError("notification failed")]
        await _complete(ctl, record)
        assert attempts == [record.summary_updated_at] * 2
        read.assert_not_called()
        rewrite.assert_not_called()
        saved = database.get_transcript_or_raise(record.id)
        assert saved["summary"] == record.summary == GENERATED
        assert saved["summaryStatus"] == record.summary_status == "completed"
        assert "summary_failed" not in _reasons(ctl)
        summarization.summarize_text.assert_awaited_once()


async def test_other_controller_cannot_start_another_paid_call_during_generation():
    record = _record()
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await release.wait()
        return GENERATED

    summarization.summarize_text.side_effect = hold
    async with _controller() as first, _controller() as other:
        database.save_transcript(record)
        owner = asyncio.create_task(_complete(first, record))
        try:
            await asyncio.wait_for(started.wait(), 5)
            await asyncio.wait_for(_complete(other, _record()), 5)
            assert (await other.transcript_view(record.id)).summary_status == "pending"
        finally:
            release.set()
            await asyncio.wait_for(owner, 5)
        assert (await other.transcript_view(record.id)).summary == GENERATED
        summarization.summarize_text.assert_awaited_once()


async def test_canceled_provider_cannot_publish_late_text_or_preview_into_manual_retry(monkeypatch):
    record = _record("youtube")
    started = asyncio.Event()
    callbacks = []

    async def canceled(*args, **kwargs):
        callbacks.append(summarization._summary_preview.get())
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return GENERATED

    async with _controller() as ctl:
        monkeypatch.setattr(ctl, "_client_count", 1)
        sent = Mock()
        monkeypatch.setattr(ctl, "_enqueue_control_broadcast", sent)
        database.save_transcript(record)
        summarization.summarize_text.side_effect = canceled
        owner = asyncio.create_task(_complete(ctl, record))
        await asyncio.wait_for(started.wait(), 5)
        owner.cancel()
        await asyncio.wait_for(owner, 5)
        saved = database.get_transcript_or_raise(record.id)
        assert (saved["summaryStatus"], saved["summary"]) == ("failed", "")
        assert "summary_completed" not in _reasons(ctl)

        async def retry(*args, **kwargs):
            callbacks[0]("<h2>Stale")
            summarization._summary_preview.get()("<h2>Fresh")
            return RETRY

        summarization.summarize_text.side_effect = retry
        assert (await ctl.summarize_transcript(record.id)).kind == "completed"
        assert [call.args[0]["html"] for call in sent.call_args_list] == ["<h2>Fresh"]
        assert database.get_transcript_or_raise(record.id)["summary"] == RETRY
        assert summarization.summarize_text.await_count == 2


@pytest.mark.parametrize("interruption", ["deleted", "replaced", "refreshed"])
async def test_auto_summary_does_not_recreate_or_overwrite_a_changed_parent(interruption):
    record = _record()

    async def replace_before_return(*args, **kwargs):
        if interruption == "deleted":
            assert database.delete_transcript(record.id)
        else:
            assert database.update_transcript_summary(record.id, RETRY)
            if interruption == "refreshed":
                # The detail read can hydrate a partial cache entry while the
                # provider is still running. This does not transfer ownership.
                record._summary_loaded = False
                assert (await ctl.transcript_view(record.id)).summary == RETRY
        return GENERATED

    summarization.summarize_text.side_effect = replace_before_return
    async with _controller() as ctl:
        database.save_transcript(record)
        await _complete(ctl, record)
        stored = database.get_transcript_or_raise(record.id)
        view = await ctl.transcript_view(record.id)
        if interruption == "deleted":
            assert stored is None and view is None
        else:
            assert stored["summary"] == view.summary == RETRY
            assert stored["summaryStatus"] == view.summary_status == "completed"
        assert "summary_completed" not in _reasons(ctl)
        summarization.summarize_text.assert_awaited_once()


@pytest.mark.parametrize("phase", ["pending", "completed"])
async def test_summary_is_invisible_and_reserved_until_the_write_settles(monkeypatch, phase):
    record = _record()
    loop = asyncio.get_running_loop()
    ready, release = asyncio.Event(), threading.Event()
    write = database.update_transcript_summary_state

    def block_result(*args, **kwargs):
        if kwargs["status"] == phase:
            loop.call_soon_threadsafe(ready.set)
            assert release.wait(10)
        return write(*args, **kwargs)

    monkeypatch.setattr(database, "update_transcript_summary_state", block_result)
    async with _controller() as ctl:
        database.save_transcript(record)
        owner = asyncio.create_task(_complete(ctl, record))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            view = await ctl.transcript_view(record.id)
            expected = "idle" if phase == "pending" else "pending"
            assert view.summary_running and view.summary_status == expected and view.summary == ""
            owner.cancel()
            await asyncio.sleep(0)
            owner.cancel()
            await asyncio.sleep(0)
            assert not owner.done()
            assert (await ctl.summarize_transcript(record.id)).kind == "already_running"
        finally:
            release.set()
            await asyncio.wait_for(owner, 5)
        stored = database.get_transcript_or_raise(record.id)
        if phase == "pending":
            assert stored["summaryStatus"] == record.summary_status == "failed"
            assert stored["summaryError"] == record.summary_error == "Summary canceled"
            summarization.summarize_text.assert_not_awaited()
        else:
            assert stored["summary"] == record.summary == GENERATED
            assert _reasons(ctl).count("summary_completed") == 1
            summarization.summarize_text.assert_awaited_once()


async def test_failed_delete_during_a_committed_write_cannot_hide_the_result(monkeypatch):
    record = _record()
    loop = asyncio.get_running_loop()
    committed, release = asyncio.Event(), threading.Event()
    write = database.update_transcript_summary_state

    def pause_ack(*args, **kwargs):
        updated = write(*args, **kwargs)
        if kwargs["status"] == "completed":
            loop.call_soon_threadsafe(committed.set)
            assert release.wait(10)
        return updated

    monkeypatch.setattr(database, "update_transcript_summary_state", pause_ack)
    async with _controller() as ctl:
        database.save_transcript(record)
        monkeypatch.setattr(ctl, "_schedule_retry_scan", Mock())
        monkeypatch.setattr(ctl._job_store, "get_by_transcript_id", Mock(side_effect=sqlite3.OperationalError()))
        owner = asyncio.create_task(_complete(ctl, record))
        ctl._register_task(record.id, owner)
        try:
            await asyncio.wait_for(committed.wait(), 5)
            deletion = asyncio.create_task(ctl.delete_transcript_record(record.id))
            await asyncio.sleep(0)
            assert ctl.transcript_was_deleted(record.id, include_pending=True)
        finally:
            release.set()
            await asyncio.wait_for(owner, 5)
        assert (await asyncio.wait_for(deletion, 5))[0] == "persistence_error"
        assert "summary_completed" not in _reasons(ctl)
        assert database.get_transcript_or_raise(record.id)["summary"] == GENERATED
        assert (await ctl.transcript_view(record.id)).summary == GENERATED
        summarization.summarize_text.assert_awaited_once()
