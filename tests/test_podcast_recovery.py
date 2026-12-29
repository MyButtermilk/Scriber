"""Podcast handoffs through real, isolated File and transcript stores."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from test_podcasts import FakeTransport, _feed, _plan

from src import database, summarization, web_api
from src.podcasts.processor import PodcastProcessor
from src.podcasts.service import PodcastService

pytestmark = pytest.mark.asyncio
FEED = "https://example.com/feed"


@pytest_asyncio.fixture
async def controller(controller_database, offline_audio_inventory, monkeypatch):
    monkeypatch.setattr(web_api.ScriberWebController, "_schedule_idle_mic_prewarm", lambda *args, **kwargs: None)
    monkeypatch.setattr(web_api.ScriberWebController, "_start_mic_watchdog", lambda *args, **kwargs: None)
    monkeypatch.setattr(summarization, "summarize_text", AsyncMock(return_value="Saved summary"))
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda *_args: 120)
    ctl = web_api.ScriberWebController(asyncio.get_running_loop())
    monkeypatch.setattr(ctl, "plan_file_upload", Mock(return_value=_plan()))
    monkeypatch.setattr(ctl, "_schedule_file_job", Mock())
    monkeypatch.setattr(ctl, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(ctl, "_request_soniox_cleanup", AsyncMock())
    try:
        yield ctl
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        ctl.shutdown()
        ctl.close_persistence_stores()


@pytest_asyncio.fixture
async def podcast(tmp_path, controller):
    service = PodcastService(
        tmp_path / "podcasts",
        PodcastProcessor(controller, poll_seconds=0.001),
        transport=FakeTransport(_feed(1)),
        notify=AsyncMock(),
    )
    try:
        await service.subscribe(FEED)
        yield service
    finally:
        await service.close()


def _saved(controller, identifier, *, live=False, summary="", status="idle", step="Completed"):
    record = web_api.TranscriptRecord(
        id=identifier,
        title="Synthetic episode",
        date="Today",
        duration="02:00",
        type="file",
        language="en",
        content="Paid transcript",
        status="completed",
        step=step,
        summary=summary,
        summary_status=status,
    )
    database.save_transcript(record)
    if live:
        controller._add_to_history(record)
    return record


def _retain_audio(podcast, episode):
    target = podcast._audio / f"{episode['id']}{episode['extension']}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"synthetic audio")
    return target


def _pause_write(monkeypatch, owner, name, should_pause):
    """Keep the executor thread before its SQL write until the test releases it."""
    ready = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    write = getattr(owner, name)

    def blocked(*args, **kwargs):
        if should_pause(*args, **kwargs):
            loop.call_soon_threadsafe(ready.set)
            assert release.wait(10)
        return write(*args, **kwargs)

    monkeypatch.setattr(owner, name, blocked)
    return ready, release


@pytest.mark.parametrize("retry", [True, False])
async def test_history_read_failure_cannot_reserve_a_new_file_attempt(controller, podcast, monkeypatch, retry):
    episode = podcast._store.claim()
    eid, tid = episode["id"], episode["transcript_id"]
    _saved(controller, tid, summary="" if retry else "Paid summary", status="failed" if retry else "completed")
    before = database.get_transcript_or_raise(tid)
    rows = database._transcript_rows

    def unavailable(conn, sql, params=()):
        if params == (tid,):
            raise sqlite3.OperationalError("history unavailable")
        return rows(conn, sql, params)

    with monkeypatch.context() as blocked:
        blocked.setattr(database, "_transcript_rows", unavailable)
        if retry:
            podcast._store.update(eid, status="failed")
            with pytest.raises(sqlite3.OperationalError):
                await podcast.queue(eid)
        else:
            await podcast._process(episode)
    assert podcast._store.episode(eid)["status"] == "failed"
    assert podcast._store.episode(eid)["transcript_id"] == tid
    assert database.get_transcript_or_raise(tid) == before
    controller.plan_file_upload.assert_not_called()
    controller._schedule_file_job.assert_not_called()
    summarization.summarize_text.assert_not_awaited()
    assert await podcast.queue(eid)
    await podcast._process(podcast._store.claim())
    assert podcast._store.episode(eid)["status"] == "completed"
    assert podcast._store.episode(eid)["transcript_id"] == tid
    assert podcast._http.downloads == []
    assert summarization.summarize_text.await_count == int(retry)


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("phase", ["pending", "completed"])
async def test_cancel_during_summary_write_holds_registration_through_commit(controller, monkeypatch, live, phase):
    tid = "c" * 32
    _saved(controller, tid, live=live, status="completed", summary="Prior")
    if not live and phase == "completed":
        ready, release = _pause_write(monkeypatch, database, "update_transcript_summary", lambda *_, **kw: True)
    else:
        ready, release = _pause_write(
            monkeypatch, database, "update_transcript_summary_state", lambda *_, **kw: kw["status"] == phase
        )
    first = asyncio.create_task(controller.summarize_transcript(tid))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        first.cancel()
        await asyncio.sleep(0)
        assert controller._summary_running(tid)
        assert (await controller.summarize_transcript(tid)).kind == "already_running"
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, 5)
    assert not controller._summary_running(tid)
    row = database.get_transcript_or_raise(tid)
    expected = ("failed", "Prior") if phase == "pending" else ("completed", "Saved summary")
    assert (row["summaryStatus"], row["summary"]) == expected
    assert row["step"] == "Completed"
    assert summarization.summarize_text.await_count == int(phase == "completed")
    summarization.summarize_text.return_value = "Newer result"
    assert (await controller.summarize_transcript(tid)).kind == "completed"
    assert (await controller.transcript_view(tid)).summary == "Newer result"
    assert database.get_transcript_or_raise(tid)["summary"] == "Newer result"


@pytest.mark.parametrize("live", [True, False])
async def test_busy_summary_commit_retries_only_the_write(controller, monkeypatch, live):
    tid = "b" * 32
    _saved(controller, tid, live=live)
    name = "update_transcript_summary_state" if live else "update_transcript_summary"
    write = getattr(database, name)
    attempts = 0

    def busy_once(*args, **kwargs):
        nonlocal attempts
        if not live or kwargs["status"] == "completed":
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("database is locked")
        return write(*args, **kwargs)

    monkeypatch.setattr(database, name, busy_once)
    assert (await controller.summarize_transcript(tid)).kind == "completed"
    assert attempts == 2
    summarization.summarize_text.assert_awaited_once()
    assert database.get_transcript_or_raise(tid)["summary"] == "Saved summary"


async def test_failed_cancel_write_does_not_replace_cancellation_with_sql_error(controller, monkeypatch):
    tid = "b" * 32
    _saved(controller, tid, live=True)
    started = asyncio.Event()

    async def hold(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    summarization.summarize_text.side_effect = hold
    owner = asyncio.create_task(controller.summarize_transcript(tid))
    try:
        await asyncio.wait_for(started.wait(), 5)
        monkeypatch.setattr(database, "update_transcript_summary_state", Mock(side_effect=sqlite3.DatabaseError()))
    finally:
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(owner, 5)
    assert not controller._summary_running(tid)
    assert database.get_transcript_or_raise(tid)["summaryStatus"] == "pending"


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("success", [True, False])
async def test_intervening_manual_attempt_consumes_queued_summary_retry(
    controller, podcast, monkeypatch, live, success
):
    first = podcast._store.claim()
    eid, tid = first["id"], first["transcript_id"]
    _saved(controller, tid, live=live, status="failed")
    podcast._store.update(eid, status="failed")
    assert await podcast.queue(eid)
    ready, release = _pause_write(monkeypatch, podcast._store, "update", lambda *_, **kw: kw["status"] == "summarizing")
    if not success:
        summarization.summarize_text.side_effect = RuntimeError("manual request failed")
    worker = asyncio.create_task(podcast._process(podcast._store.claim()))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        result = await controller.summarize_transcript(tid)
        expected = "completed" if success else "failed"
        assert result.kind == expected
    finally:
        release.set()
        await asyncio.wait_for(worker, 5)
    summarization.summarize_text.assert_awaited_once()
    assert podcast._store.episode(eid)["status"] == expected
    assert database.get_transcript_or_raise(tid)["summaryStatus"] == expected
    assert podcast._http.downloads == []


@pytest.mark.parametrize("live", [True, False])
async def test_manual_success_after_last_podcast_poll_survives_summary_admission(
    controller, podcast, monkeypatch, live
):
    episode = podcast._store.claim()
    eid, tid = episode["id"], episode["transcript_id"]
    _saved(controller, tid, live=live)
    observed, resume = asyncio.Event(), asyncio.Event()
    read = podcast._processor.view

    async def hold_last_poll(identifier, **kwargs):
        snapshot = await read(identifier, **kwargs)
        if not observed.is_set() and podcast._store.episode(eid)["status"] == "summarizing":
            assert not snapshot.summary and not snapshot.summary_running
            observed.set()
            await resume.wait()
        return snapshot

    monkeypatch.setattr(podcast._processor, "view", hold_last_poll)
    worker = asyncio.create_task(podcast._process(episode))
    try:
        await asyncio.wait_for(observed.wait(), 5)
        assert (await controller.summarize_transcript(tid)).kind == "completed"
        summarization.summarize_text.return_value = "Unwanted replacement"
    finally:
        resume.set()
        await asyncio.wait_for(worker, 5)
    assert podcast._store.episode(eid)["status"] == "completed"
    assert database.get_transcript_or_raise(tid)["summary"] == "Saved summary"
    summarization.summarize_text.assert_awaited_once()


@pytest.mark.parametrize("live", [True, False])
async def test_revision_change_between_summary_read_and_pending_cannot_start_a_provider(controller, monkeypatch, live):
    tid = "e" * 32
    _saved(controller, tid, live=live, status="failed")
    view = await controller.transcript_view(tid, durable=True)
    ready, release = _pause_write(
        monkeypatch, database, "update_transcript_summary_state", lambda *_, **kw: kw["status"] == "pending"
    )
    owner = asyncio.create_task(
        controller.summarize_transcript(tid, expected_summary=(view.summary_status, view.summary_updated_at))
    )
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert database.update_transcript_summary(tid, "Other success")
    finally:
        release.set()
        result = await asyncio.wait_for(owner, 5)
    assert result.kind == "already_running"
    assert database.get_transcript_or_raise(tid)["summary"] == "Other success"
    summarization.summarize_text.assert_not_awaited()


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
async def test_superseded_summary_cannot_overwrite_a_newer_durable_result(controller, monkeypatch, live, cancel):
    tid = "f" * 32
    _saved(controller, tid, live=live)
    started, finish = asyncio.Event(), asyncio.Event()

    async def hold_provider(*args, **kwargs):
        started.set()
        await finish.wait()
        return "Superseded"

    monkeypatch.setattr(summarization, "summarize_text", AsyncMock(side_effect=hold_provider))
    view = await controller.transcript_view(tid, durable=True)
    owner = asyncio.create_task(
        controller.summarize_transcript(tid, expected_summary=(view.summary_status, view.summary_updated_at))
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert database.update_transcript_summary(tid, "Newer durable result")
        if cancel:
            owner.cancel()
    finally:
        finish.set()
        await asyncio.wait_for(asyncio.gather(owner, return_exceptions=True), 5)
    assert owner.cancelled() is cancel
    if not cancel:
        assert owner.result().summary != "Superseded"
    saved = database.get_transcript_or_raise(tid)
    assert (saved["summaryStatus"], saved["summary"]) == ("completed", "Newer durable result")
    assert (await controller.transcript_view(tid)).summary == "Newer durable result"


@pytest.mark.parametrize("live", [True, False])
async def test_durable_deletion_intent_never_authorizes_file_or_summary(controller, podcast, live):
    episode = podcast._store.claim()
    tid = episode["transcript_id"]
    _saved(controller, tid, live=live, step="Deleting")
    audio = _retain_audio(podcast, episode)
    assert (await controller.summarize_transcript(tid)).kind == "not_found"
    await podcast._process(episode)
    assert podcast._store.episode(episode["id"])["status"] == "failed"
    assert database.get_transcript_or_raise(tid)["step"] == "Deleting"
    assert audio.exists()
    podcast._notify.assert_not_awaited()
    controller.plan_file_upload.assert_not_called()
    summarization.summarize_text.assert_not_awaited()


@pytest.mark.parametrize("auto", [False, True])
async def test_failed_summary_commit_never_becomes_a_cached_success(controller, podcast, auto):
    episode = podcast._store.claim()
    eid, tid = episode["id"], episode["transcript_id"]
    record = _saved(controller, tid, live=True)
    audio = _retain_audio(podcast, episode)
    with closing(sqlite3.connect(database._DB_PATH)) as history, history:
        history.execute(
            """CREATE TRIGGER reject_summary BEFORE UPDATE OF summary ON transcripts
               WHEN NEW.summary <> '' BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"""
        )
    if auto:
        # File may have finished its own attempt before the next episode poll.
        await controller._auto_summarize_record(record, record.content, workflow="file", provider="soniox")
    await podcast._process(episode)
    assert podcast._store.episode(eid)["status"] == "failed"
    assert database.get_transcript_or_raise(tid)["summary"] == ""
    if not auto:
        assert record.summary == ""
    assert record.summary_status == "failed"
    assert audio.exists()
    podcast._notify.assert_not_awaited()
    with closing(sqlite3.connect(database._DB_PATH)) as history, history:
        history.execute("DROP TRIGGER reject_summary")
    summarization.summarize_text.return_value = "Confirmed second attempt"
    assert await podcast.queue(eid)
    await podcast._process(podcast._store.claim())
    assert database.get_transcript_or_raise(tid)["summary"] == "Confirmed second attempt"
    assert podcast._store.episode(eid)["status"] == "completed"
    assert summarization.summarize_text.await_count == 2
    assert not audio.exists()
    controller.plan_file_upload.assert_not_called()
    podcast._notify.assert_awaited_once()


async def test_queued_preview_expires_before_the_next_summary_read(controller, monkeypatch):
    tid = "d" * 32
    _saved(controller, tid)
    key = f"summary_preview:{tid}"
    monkeypatch.setattr(controller, "_client_count", 1)
    monkeypatch.setattr(controller, "_ensure_control_broadcast_task", lambda: None)

    async def preview(*args, **kwargs):
        summarization._summary_preview.get()("<h2>Old preview")
        assert key in controller._pending_control_payloads
        return "Summary"

    summarization.summarize_text.side_effect = preview
    assert (await controller.summarize_transcript(tid)).kind == "completed"
    assert key not in controller._pending_control_payloads
    controller._pending_control_payloads[key] = {"html": "Expired"}
    read = controller.transcript_view

    async def read_again(identifier):
        assert controller._summary_running(tid)
        assert key not in controller._pending_control_payloads
        return await read(identifier)

    monkeypatch.setattr(controller, "transcript_view", read_again)
    assert (await controller.summarize_transcript(tid)).kind == "completed"
    assert key not in controller._pending_control_payloads


@pytest.mark.parametrize("live", [True, False])
async def test_delete_before_first_completion_write_keeps_audio_and_allows_explicit_retry(
    controller, podcast, monkeypatch, live
):
    episode = podcast._store.claim()
    eid, tid = episode["id"], episode["transcript_id"]
    _saved(controller, tid, live=live)
    audio = _retain_audio(podcast, episode)
    ready, release = _pause_write(monkeypatch, podcast._store, "update", lambda *_, **kw: kw["status"] == "completed")
    task = asyncio.create_task(podcast._process(episode))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert podcast._store.episode(eid)["status"] == "summarizing"
        assert (await controller.delete_transcript_record(tid))[0] == "deleted"
    finally:
        release.set()
        await asyncio.wait_for(task, 5)
    assert database.get_transcript_or_raise(tid) is None
    assert podcast._store.episode(eid)["status"] == "failed"
    assert audio.exists()
    podcast._notify.assert_not_awaited()
    assert await podcast.queue(eid)
    assert podcast._store.episode(eid)["transcript_id"] != tid


@pytest.mark.parametrize("original_file", [False, True])
@pytest.mark.parametrize("result", ["completed", "failed_summary"])
async def test_resubscription_recovers_the_paid_file_retry(controller, podcast, monkeypatch, original_file, result):
    initial = podcast._store.claim()
    eid, original = initial["id"], initial["transcript_id"]
    if original_file:
        failed = _saved(controller, original)
        failed.status = "failed"
        failed.content = ""
        database.save_transcript(failed)
    podcast._store.update(eid, status="failed")
    assert await podcast.queue(eid)
    retry = podcast._store.claim()
    tid = retry["transcript_id"]
    assert tid != original
    if result == "failed_summary":
        _saved(controller, tid, status="failed")
    else:
        _saved(controller, tid, summary="Success on retry", status="completed")
    await podcast._process(retry)
    expected = "failed" if result == "failed_summary" else "completed"
    assert podcast._store.episode(eid)["status"] == expected
    assert await podcast.unsubscribe(initial["subscription_id"])
    assert await podcast.subscribe(FEED) == initial["subscription_id"]
    monkeypatch.setattr(controller, "start_file_transcription", AsyncMock(side_effect=AssertionError("paid replay")))
    resumed = podcast._store.claim()
    assert resumed["transcript_id"] == tid and not resumed["admission_pending"]
    await podcast._process(resumed)
    assert podcast._store.episode(eid)["status"] == expected
    assert podcast._http.downloads == []
    controller.start_file_transcription.assert_not_awaited()
    summarization.summarize_text.assert_not_awaited()
    assert (await controller.delete_transcript_record(tid))[0] == "deleted"
    with closing(sqlite3.connect(database._DB_PATH)) as history:
        assert history.execute("SELECT 1 FROM podcast_transcript_links WHERE episode_id=?", (eid,)).fetchone() is None


async def test_unsubscribe_must_save_a_legacy_retry_link_before_releasing_any_audio(controller, podcast):
    initial = podcast._store.claim()
    eid = initial["id"]
    tid = "a" * 32
    _saved(controller, tid, status="failed")
    audio = _retain_audio(podcast, initial)
    podcast._store.update(eid, status="failed", transcript_id=tid)
    with closing(sqlite3.connect(database._DB_PATH)) as history, history:
        history.execute(
            """CREATE TRIGGER reject_link BEFORE INSERT ON podcast_transcript_links
               BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"""
        )
    with pytest.raises(sqlite3.IntegrityError):
        await podcast.unsubscribe(initial["subscription_id"])
    assert audio.exists()
    assert podcast._store.episode(eid)["transcript_id"] == tid
    with closing(sqlite3.connect(database._DB_PATH)) as history, history:
        history.execute("DROP TRIGGER reject_link")
    assert await podcast.unsubscribe(initial["subscription_id"])
    assert not audio.exists()
    assert await podcast.subscribe(FEED) == initial["subscription_id"]
    assert podcast._store.claim()["transcript_id"] == tid


@pytest.mark.parametrize("committed", [True, False])
async def test_delete_waiting_for_job_lock_blocks_completion_or_stale_notification(
    controller, podcast, monkeypatch, committed
):
    episode = podcast._store.claim()
    eid, tid = episode["id"], episode["transcript_id"]
    _saved(controller, tid, live=True, summary="Confirmed summary", status="completed")
    audio = _retain_audio(podcast, episode)
    owner, name = (podcast, "_discard_completed_audio") if committed else (podcast._store, "episode")
    ready, release = _pause_write(monkeypatch, owner, name, lambda *_: True)
    worker = asyncio.create_task(podcast._process(episode))
    async with controller._resume_jobs_lock:
        try:
            await asyncio.wait_for(ready.wait(), 5)
            deletion = asyncio.create_task(controller.delete_transcript_record(tid), eager_start=True)
            assert tid in controller._deleting_transcript_ids
            assert not controller.transcript_was_deleted(tid)
        finally:
            release.set()
            await asyncio.wait_for(worker, 5)
    assert (await asyncio.wait_for(deletion, 5))[0] == "deleted"
    assert podcast._store.episode(eid)["status"] == ("completed" if committed else "failed")
    assert audio.exists() is not committed
    podcast._notify.assert_not_awaited()


async def test_failed_identity_lookup_preserves_the_unclaimed_queue_entry(controller, podcast):
    with closing(sqlite3.connect(database._DB_PATH)) as history, history:
        history.execute("ALTER TABLE podcast_transcript_links RENAME TO inaccessible_links")
    with pytest.raises(sqlite3.OperationalError):
        podcast._store.claim()
    with closing(sqlite3.connect(database._DB_PATH)) as history, history:
        history.execute("ALTER TABLE inaccessible_links RENAME TO podcast_transcript_links")
    assert podcast._store.claim()["admission_pending"]
    assert podcast._http.downloads == []


@pytest.mark.parametrize("old_job", [False, True])
async def test_parent_arriving_during_file_probe_is_not_rewritten_or_rolled_back(
    controller, podcast, monkeypatch, old_job
):
    episode = podcast._store.claim()
    tid = episode["transcript_id"]
    if old_job:
        controller._job_store.enqueue(transcript_id=tid, job_type="file", job_id=tid)
        assert controller._job_store.mark_completed(tid)
        controller._job_ids_by_transcript[tid] = tid

    def finish_another_import(*_args):
        _saved(controller, tid, summary="First result", status="completed")
        return 120

    async def observe_stage(stage):
        assert stage != "transcribing", "a conflicting File admission was accepted"

    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", finish_another_import)
    with pytest.raises(web_api.TranscriptPersistenceError):
        await podcast._processor.process(_retain_audio(podcast, episode), "Episode", tid, _plan(), observe_stage)
    assert not (controller.file_upload_root / f"podcast-{tid}").exists()
    assert database.get_transcript_or_raise(tid)["content"] == "Paid transcript"
    assert database.get_transcript_or_raise(tid)["summary"] == "First result"
    job = controller._job_store.get_by_transcript_id(tid)
    assert (job.status.value if job else None) == ("completed" if old_job else None)
    controller._schedule_file_job.assert_not_called()
    assert not controller.has_transcript_record(tid)


async def test_existing_upload_workspace_is_not_adopted_or_erased(controller, podcast):
    episode = podcast._store.claim()
    tid = episode["transcript_id"]
    target = controller.file_upload_root / f"podcast-{tid}" / "episode.mp3"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"previous admission")
    await asyncio.wait_for(podcast._process(episode), 5)
    assert target.read_bytes() == b"previous admission"
    assert podcast._store.episode(episode["id"])["status"] == "failed"
    assert database.get_transcript_or_raise(tid) is None
    controller._schedule_file_job.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "mp3",
        "webm",
        "another_name",
        "video",
        "video_extract",
        "temporary",
        "two_workspaces",
        "second_file",
        "replaced",
        "hard_link",
        "other_job",
    ],
)
async def test_interrupted_podcast_admission_cleans_only_an_unambiguous_upload(controller, podcast, case, tmp_path):
    episode = podcast._store.claim()
    original = _retain_audio(podcast, episode)
    tid = episode["transcript_id"]
    directory = controller.file_upload_root / f"podcast-{tid}"
    directory.mkdir(parents=True)
    filename = {
        "another_name": "other.mp3",
        "webm": "episode.webm",
        "video": "episode.mp4",
        "video_extract": "episode.audio.webm",
        "temporary": "episode.compressed.webm",
    }.get(case, "episode.mp3")
    uploaded = directory / filename
    uploaded.write_bytes(b"private File copy")
    record = web_api.TranscriptRecord(
        id=tid,
        title="A podcast title / different from the file name",
        date="Today",
        duration="02:00",
        status="processing",
        step="Queued",
        type="file",
        language="en",
        source_url=str(uploaded),
    )
    await controller._ensure_artifact_transcript_row(record)
    assert database.get_transcript_or_raise(tid)["sourceUrl"] == ""
    other = None
    if case == "two_workspaces":
        other = controller.file_upload_root / tid / "episode.mp3"
        other.parent.mkdir()
        other.write_bytes(b"independent upload")
    elif case == "second_file":
        other = directory / "other.txt"
        other.write_text("unowned", encoding="utf-8")
    elif case == "replaced":
        later = uploaded.stat().st_mtime + 30
        os.utime(uploaded, (later, later))
    elif case == "hard_link":
        other = tmp_path / "linked.mp3"
        other.hardlink_to(uploaded)
    elif case == "other_job":
        controller._job_store.enqueue(
            transcript_id="b" * 32, job_type="file", job_id="b" * 32, payload={"path": str(uploaded)}
        )
    await controller._sweep_startup_background_admission_orphans(discover=True)
    clean = case in {"mp3", "webm"}
    assert uploaded.exists() is not clean
    assert database.transcript_exists_or_raise(tid) is not clean
    assert original.read_bytes() == b"synthetic audio"
    if other is not None:
        assert other.exists()
