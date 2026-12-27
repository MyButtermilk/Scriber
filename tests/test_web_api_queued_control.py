"""Control pending work before it has acquired a local runner after restart."""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from test_web_api_checkpoint_resume import failed_checkpoint_job

from src import database
from src.api import transcript_routes
from src.data import job_store
from src.data.job_store import JobStatus, JobStore
from src.web_api import ScriberWebController, TranscriptRecord

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def restarted(controller_database, monkeypatch, request):
    kind = request.param
    key = "delayed-" + kind
    if kind == "file":
        path = controller_database.parent / "downloads" / "files" / key / "source.mp3"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"synthetic audio")
        source = str(path)
    else:
        source = "https://www.youtube.com/watch?v=synthetic01"
    rec = TranscriptRecord(
        id=key,
        type=kind,
        title="Test",
        date="Today",
        step="Queued",
        duration="00:04",
        language="en",
        source_url=source,
        status="processing",
        content="partial text",
    )
    database.save_transcript(rec)
    store = JobStore(controller_database)
    job = store.enqueue(transcript_id=key, job_type=kind, payload={"path" if kind == "file" else "url": source})
    assert store.mark_running(job.id)
    assert store.set_retry(job.id, retry_at=(datetime.now() + timedelta(minutes=5)).isoformat())
    store.close()
    database._close_all_connections()

    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(controller_database))
    monkeypatch.setattr(ctl, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(ctl, "_broadcast_history_updated", AsyncMock())
    schedule = Mock(return_value=True)
    monkeypatch.setattr(ctl, "_schedule_file_job", schedule)
    monkeypatch.setattr(ctl, "_schedule_youtube_job", schedule)
    try:
        assert await ctl.resume_pending_jobs(recover_running=True) == 0
        assert not ctl.has_transcript_record(key)
        yield ctl, rec, job, schedule
    finally:
        ctl.close_persistence_stores()


def control_request(ctl, key, action):
    app = web.Application()
    transcript_routes.register_transcript_routes(app, controller=ctl, renderer=Mock())
    method = "POST" if action == "cancel" else "DELETE"
    suffix = "/cancel" if action == "cancel" else ""
    return make_mocked_request(method, f"/api/transcripts/{key}{suffix}", match_info={"id": key}, app=app)


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
@pytest.mark.parametrize("action", ["cancel", "delete"])
async def test_delayed_retry_can_be_stopped_or_deleted_on_restart(restarted, action):
    ctl, rec, job, schedule = restarted
    assert (await ctl.get_transcript(rec.id))["status"] == "processing"
    request = control_request(ctl, rec.id, action)
    response = (
        await transcript_routes.stop_transcript(request)
        if action == "cancel"
        else await transcript_routes.delete_transcript(request)
    )
    await ctl.resume_pending_jobs()
    schedule.assert_not_called()
    assert response.status == 200
    if action == "cancel":
        assert ctl._job_store.get(job.id).status == JobStatus.CANCELED
        persisted = database.get_transcript(rec.id)
        assert persisted["status"] == "stopped"
        assert persisted["content"] == rec.content
    else:
        assert ctl._job_store.get(job.id) is None
        assert database.get_transcript(rec.id) is None


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
@pytest.mark.parametrize("action", ["cancel", "delete", "claim", "keep"])
async def test_late_retry_write_only_applies_to_the_same_queued_attempt(restarted, controller_database, action):
    peer, rec, job, _ = restarted
    owner = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(controller_database))
    owner._schedule_retry_scan = Mock()
    owner._broadcast_history_updated = AsyncMock()
    owner._remember_job_id(rec.id, job.id)
    owner._add_to_history(rec)
    try:
        assert owner._job_store.mark_running(job.id)
        assert await owner._schedule_retry_if_allowed(rec, TimeoutError("local timeout"))
        if action == "cancel":
            response = await transcript_routes.stop_transcript(control_request(peer, rec.id, action))
            assert response.status == 200
        elif action == "delete":
            response = await transcript_routes.delete_transcript(control_request(peer, rec.id, action))
            assert response.status == 200
        elif action == "claim":
            assert peer._job_store.mark_running(job.id)
            # A second retry of the same job has a new attempt number.
            assert peer._job_store.set_retry(job.id, retry_at=(datetime.now() + timedelta(minutes=5)).isoformat())
        before = database.get_transcript_or_raise(rec.id)
        await owner._finish_media_job(rec, workflow=rec.type, provider="soniox", started_at=0)
        after = database.get_transcript_or_raise(rec.id)
        if action == "keep":
            assert after["step"].startswith("Retrying")
            assert after["content"] == ""
        else:
            assert before == after
            assert not owner.has_transcript_record(rec.id)
    finally:
        owner.close_persistence_stores()


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
async def test_an_uncertain_admission_never_bypasses_the_retry_deadline(restarted):
    ctl, rec, job, schedule = restarted
    ctl._uncertain_job_commits[rec.id] = job.id
    assert ctl._job_store.seconds_until_next_retry() > 0
    await ctl.resume_pending_jobs()
    schedule.assert_not_called()
    assert ctl._job_store.get(job.id).status == JobStatus.QUEUED


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
async def test_an_uncertain_admission_obeys_the_same_concurrency_limit(restarted):
    ctl, rec, job, schedule = restarted
    assert ctl._job_store.set_retry(job.id, retry_at="")
    ctl._uncertain_job_commits[rec.id] = job.id
    ctl._job_concurrency_limit = 1
    ctl._running_tasks["occupied"] = asyncio.current_task()
    try:
        await ctl.resume_pending_jobs()
        schedule.assert_not_called()
    finally:
        ctl._running_tasks.pop("occupied")
    await ctl.resume_pending_jobs()
    schedule.assert_called_once()


@pytest.mark.parametrize("restarted", ["file"], indirect=True)
async def test_delete_leaves_another_controllers_running_job_and_source_untouched(restarted):
    ctl, rec, job, schedule = restarted
    assert ctl._job_store.mark_running(job.id)
    response = await transcript_routes.delete_transcript(control_request(ctl, rec.id, "delete"))
    assert response.status == 409
    assert database.get_transcript(rec.id)["status"] == "processing"
    assert ctl._job_store.get(job.id).status == JobStatus.RUNNING
    assert rec.id not in ctl._uncertain_job_commits
    schedule.assert_not_called()


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
async def test_cached_cancel_reserves_the_parent_before_publication_on_queue_failure(restarted, controller_database):
    ctl, rec, job, _ = restarted
    ctl._remember_job_id(rec.id, job.id)
    ctl._add_to_history(rec)
    peer = JobStore(controller_database)
    assert peer.mark_running(job.id)
    assert peer.set_retry(job.id, retry_at="")
    original = ctl._job_store.mark_terminal_projection_pending
    finalize = ctl._finalize_canceled_background_job
    claimed = []

    def fail_first_write(*args, **kwargs):
        if kwargs.get("pending_only"):
            raise sqlite3.OperationalError("pending write unavailable")
        return original(*args, **kwargs)

    async def concurrent_dispatch(current):
        guard = partial(database.dispatch_parent_guard, transcript_id=rec.id)
        claimed.append(peer.mark_running(job.id, dispatch_guard=guard))
        await finalize(current)

    try:
        with (
            patch.object(ctl._job_store, "mark_terminal_projection_pending", side_effect=fail_first_write),
            patch.object(ctl, "_finalize_canceled_background_job", side_effect=concurrent_dispatch),
        ):
            assert await ctl.cancel_transcript(rec.id)
        assert claimed == [False]
        assert peer.get(job.id).status == JobStatus.CANCELED
        assert database.get_transcript_or_raise(rec.id)["status"] == "stopped"
    finally:
        peer.close()


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
@pytest.mark.parametrize("cached", [False, True])
async def test_history_alone_can_block_a_retry_across_restart_when_queue_updates_fail(
    restarted, controller_database, cached
):
    ctl, rec, job, schedule = restarted
    if cached:
        ctl._add_to_history(rec)
        ctl._remember_job_id(rec.id, job.id)
    with ctl._job_store._connect() as conn:
        conn.execute(
            """CREATE TRIGGER reject_job_update BEFORE UPDATE OF status ON jobs
            BEGIN SELECT RAISE(FAIL, 'queue status unavailable'); END"""
        )
    try:
        response = await transcript_routes.stop_transcript(control_request(ctl, rec.id, "cancel"))
        assert response.status == 200
        assert database.get_transcript(rec.id)["status"] == "stopped"
        assert database.get_transcript(rec.id)["content"] == rec.content
        assert ctl._job_store.get(job.id).status == JobStatus.QUEUED
        schedule.assert_not_called()
    finally:
        with ctl._job_store._connect() as conn:
            conn.execute("DROP TRIGGER reject_job_update")
    peer = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(controller_database))
    try:
        with (
            patch.object(job_store, "_now_iso", return_value=(datetime.now() + timedelta(hours=1)).isoformat()),
            patch.object(peer, f"_schedule_{rec.type}_job") as start,
        ):
            assert await peer.resume_pending_jobs(recover_running=True) == 0
            start.assert_not_called()
            assert peer._job_store.get(job.id).status == JobStatus.CANCELED
    finally:
        peer.close_persistence_stores()


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
@pytest.mark.parametrize("failure", ["history", "lookup", "write"])
async def test_cold_cancel_persists_only_the_original_revision_after_an_outage(restarted, failure):
    ctl, rec, job, schedule = restarted
    target, name = {
        "history": (database, "_get_connection"),
        "lookup": (ctl._job_store, "_connect"),
        "write": (ctl._job_store, "cancel_pending_transcript"),
    }[failure]
    with (
        patch.object(target, name, side_effect=sqlite3.OperationalError("busy")),
        patch.object(ctl._job_store, "project_inactive_parent", side_effect=sqlite3.OperationalError("busy")),
    ):
        response = await transcript_routes.stop_transcript(control_request(ctl, rec.id, "cancel"))
    assert response.status == 503
    with patch.object(job_store, "_now_iso", return_value=(datetime.now() + timedelta(hours=1)).isoformat()):
        assert await ctl.resume_pending_jobs() == 0
    assert ctl._job_store.get(job.id).status == JobStatus.CANCELED
    assert database.get_transcript(rec.id)["content"] == rec.content
    assert not ctl._pending_retry_cancels
    schedule.assert_not_called()


@pytest.mark.parametrize("restarted", ["file"], indirect=True)
async def test_delayed_stop_is_not_permission_to_cancel_the_next_attempt(restarted):
    ctl, rec, job, schedule = restarted
    with (
        patch.object(ctl._job_store, "cancel_pending_transcript", side_effect=sqlite3.OperationalError("busy")),
        patch.object(ctl._job_store, "project_inactive_parent", side_effect=sqlite3.OperationalError("busy")),
    ):
        response = await transcript_routes.stop_transcript(control_request(ctl, rec.id, "cancel"))
    assert response.status == 503
    assert ctl._job_store.mark_running(job.id)
    assert ctl._job_store.set_retry(job.id, retry_at="")
    assert await ctl.resume_pending_jobs() == 1
    schedule.assert_called_once()
    assert ctl._job_store.get(job.id).status == JobStatus.QUEUED
    assert not ctl._pending_retry_cancels


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
@pytest.mark.parametrize("foreign_attempt", [False, True])
@pytest.mark.parametrize("failure", ["lookup", "both_writes"])
async def test_cached_stop_survives_outage_without_replaying_or_canceling_a_peer(restarted, failure, foreign_attempt):
    ctl, rec, job, schedule = restarted
    store = ctl._job_store
    original = store.get(job.id)
    ctl._remember_job_id(rec.id, job.id)
    ctl._uncertain_job_commits[rec.id] = job.id
    ctl._add_to_history(rec)
    with (
        patch.object(
            store,
            "_connect" if failure == "lookup" else "mark_terminal_projection_pending",
            side_effect=sqlite3.OperationalError("busy"),
        ),
        patch.object(database, "stop_queued_parent", side_effect=sqlite3.OperationalError("busy")),
    ):
        response = await transcript_routes.stop_transcript(control_request(ctl, rec.id, "cancel"))
    assert response.status == 503
    assert ctl._pending_retry_cancels[rec.id] == (job.id, original.attempts, original.updated_at)
    assert rec.id not in ctl._uncertain_job_commits
    if foreign_attempt:
        assert store.mark_running(job.id)
        assert store.set_retry(job.id, retry_at="")
    with patch.object(job_store, "_now_iso", return_value=(datetime.now() + timedelta(hours=1)).isoformat()):
        assert await ctl.resume_pending_jobs() == int(foreign_attempt)
    assert not ctl._pending_retry_cancels
    if foreign_attempt:
        schedule.assert_called_once()
        assert store.get(job.id).status == JobStatus.QUEUED
        assert database.get_transcript(rec.id)["status"] == "processing"
    else:
        schedule.assert_not_called()
        assert store.get(job.id).status == JobStatus.CANCELED
        assert database.get_transcript(rec.id)["status"] == "stopped"


@pytest.mark.parametrize("restarted", ["file"], indirect=True)
@pytest.mark.parametrize("status", ["processing", "failed", "stopped"])
async def test_cached_admission_does_not_authorize_deleting_a_running_peer(restarted, status):
    ctl, rec, job, schedule = restarted
    ctl._add_to_history(replace(rec, status=status))
    ctl._remember_job_id(rec.id, job.id)
    assert ctl._job_store.mark_running(job.id)
    assert ctl._job_store.mark_provider_request_may_be_committed(job.id)
    response = await transcript_routes.delete_transcript(control_request(ctl, rec.id, "delete"))
    assert response.status == 409
    assert database.get_transcript(rec.id)["status"] == "processing"
    assert ctl._job_store.get(job.id).status == JobStatus.RUNNING
    assert Path(rec.source_url).is_file()
    assert not ctl._deleting_transcript_ids
    schedule.assert_not_called()


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
@pytest.mark.parametrize("change", ["stop", "reschedule", "replacement"])
async def test_worker_rechecks_eligibility_under_the_sqlite_writer_lock(restarted, change):
    ctl, rec, job, _ = restarted
    store = ctl._job_store
    assert store.set_retry(job.id, retry_at="")
    ctl._add_to_history(rec)
    ctl._remember_job_id(rec.id, job.id)
    assert store.list_pending()[0].id == job.id
    if change == "stop":
        database.save_transcript(replace(rec, status="stopped"))
    elif change == "reschedule":
        assert store.set_retry(job.id, retry_at=(datetime.now() + timedelta(minutes=1)).isoformat())
    else:
        store.enqueue(transcript_id=rec.id, job_id=job.id + "-replacement", job_type=rec.type, payload=job.payload)
    assert not await ctl._set_job_running_async(rec.id)
    assert not ctl.has_transcript_record(rec.id)
    assert store.get(job.id).attempts == 1
    assert store.get(job.id).status == JobStatus.QUEUED


@pytest.mark.parametrize("restarted", ["file"], indirect=True)
async def test_delayed_admission_receipt_does_not_replace_a_peers_completed_text(restarted):
    ctl, rec, job, schedule = restarted
    ctl._add_to_history(rec)
    ctl._uncertain_job_commits[rec.id] = job.id
    snapshot = ctl._job_store.get(job.id)
    assert ctl._job_store.mark_running(job.id)
    database.save_transcript(replace(rec, content="Final transcript", status="completed"))
    assert ctl._job_store.mark_completed(job.id)
    await ctl._adopt_exact_uncertain_job(snapshot)
    assert database.get_transcript(rec.id)["content"] == "Final transcript"
    assert not ctl.has_transcript_record(rec.id)
    schedule.assert_not_called()


@pytest.mark.parametrize("restarted", ["file"], indirect=True)
async def test_delete_reports_storage_failure_instead_of_missing_and_releases_gate(restarted):
    ctl, rec, job, schedule = restarted
    with patch.object(database, "_get_connection", side_effect=sqlite3.OperationalError("offline")):
        response = await transcript_routes.delete_transcript(control_request(ctl, rec.id, "delete"))
    assert response.status == 500
    assert not ctl._deleting_transcript_ids
    assert ctl._job_store.get(job.id).status == JobStatus.QUEUED
    assert Path(rec.source_url).is_file()
    schedule.assert_not_called()


@pytest.mark.parametrize("restarted", ["file", "youtube"], indirect=True)
async def test_evicted_job_id_cannot_turn_a_peer_into_a_local_cancel(restarted, controller_database):
    ctl, rec, job, schedule = restarted
    ctl._remember_job_id(rec.id, job.id)
    ctl._add_to_history(rec)
    for index in range(ctl._job_id_cache_limit):
        ctl._remember_job_id(f"other-{index}", f"other-{index}")
    assert ctl.has_transcript_record(rec.id) and rec.id not in ctl._job_ids_by_transcript
    peer = JobStore(controller_database)
    try:
        assert peer.set_retry(job.id, retry_at="")
        assert peer.mark_running(job.id, dispatch_guard=partial(database.dispatch_parent_guard, transcript_id=rec.id))
        assert peer.mark_provider_request_may_be_committed(job.id)
        running = peer.get(job.id)
        response = await transcript_routes.delete_transcript(control_request(ctl, rec.id, "delete"))
        assert response.status == 409
        assert peer.get(job.id) == running
        assert database.get_transcript_or_raise(rec.id)["status"] == "processing"
        if rec.type == "file":
            assert Path(rec.source_url).is_file()
        schedule.assert_not_called()
    finally:
        peer.close()


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("pause", ["claim", "lost_ack", "history_only", "parent_write"])
async def test_delayed_delete_cannot_follow_a_stop_into_a_resumed_checkpoint(
    controller_database, offline_audio_inventory, monkeypatch, split, cached, pause
):
    path = controller_database.with_name("jobs.db") if split else controller_database
    monkeypatch.setattr(ScriberWebController, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(ScriberWebController, "_broadcast_history_updated", AsyncMock())
    owner, store, job, rec, source, _ = await failed_checkpoint_job(path)
    peer = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(path))
    started, release = asyncio.Event(), asyncio.Event()
    claim = store.cancel_pending_transcript
    method = (
        "_transition_terminal_parent_to_db_async" if pause == "parent_write" else "_finalize_canceled_background_job"
    )
    original = getattr(owner, method)

    def claim_with_fault(pending):
        if pause == "history_only":
            raise sqlite3.OperationalError("queue unavailable")
        result = claim(pending)
        if pause == "lost_ack":
            assert result == job.id
            raise sqlite3.OperationalError("acknowledgement lost")
        return result

    async def hold_worker(record, file_path, *, provider):
        assert file_path == source
        assert await peer._mark_job_provider_request_may_be_committed(record, provider=provider)
        started.set()
        await release.wait()

    async def resume_before_projection(record):
        assert await peer.resume_pending_jobs() == 0
        assert store.get(job.id).status == JobStatus.CANCELED
        assert await peer.resume_checkpointed_transcription(rec.id)
        await asyncio.wait_for(started.wait(), 5)
        running = store.get(job.id)
        assert running.attempts == 2 and running.status == JobStatus.RUNNING
        assert not store.mark_terminal_projection_pending(
            job.id, status=JobStatus.CANCELED, expected_projection=original_queue
        )
        result = await original(record)
        assert store.get(job.id) == running
        return result

    try:
        monkeypatch.setattr(owner, "_schedule_file_job", Mock(return_value=True))
        monkeypatch.setattr(peer, "_run_file_transcription", hold_worker)
        assert await owner.resume_checkpointed_transcription(rec.id)
        original_queue = store.get(job.id)
        if not cached:
            owner._remove_from_history(rec.id)
            owner._job_ids_by_transcript.pop(rec.id, None)
        monkeypatch.setattr(store, "cancel_pending_transcript", claim_with_fault)
        monkeypatch.setattr(owner, method, resume_before_projection)
        response = await transcript_routes.delete_transcript(control_request(owner, rec.id, "delete"))
        assert response.status == 409
        assert not peer._running_tasks[rec.id].done()
        assert store.get(job.id).status == JobStatus.RUNNING
        assert database.get_transcript_or_raise(rec.id)["status"] == "processing"
        assert source.is_file() and store.has_transcription_checkpoint(job.id)
        assert not owner.has_transcript_record(rec.id)
        assert not owner._uncertain_job_commits and not owner._pending_retry_cancels
    finally:
        release.set()
        await asyncio.gather(*peer._running_tasks.values())
        await peer._wait_for_detached_tasks()
        peer.close_persistence_stores()
        owner.close_persistence_stores()


@pytest.mark.parametrize("split", [False, True])
async def test_old_acknowledgement_cannot_clear_a_second_queued_stop(controller_database, monkeypatch, split):
    path = controller_database.with_name("jobs.db") if split else controller_database
    monkeypatch.setattr(ScriberWebController, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(ScriberWebController, "_schedule_file_job", Mock(return_value=True))
    monkeypatch.setattr(ScriberWebController, "_broadcast_history_updated", AsyncMock())
    owner, store, job, rec, source, _ = await failed_checkpoint_job(path)
    peer = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(path))
    retain = owner._retain_checkpoint_source

    async def stop_again_before_ack(record):
        assert await retain(record)
        assert await peer.resume_checkpointed_transcription(rec.id)
        # Simulate interruption after the second stop committed to the queue.
        assert peer._job_store.cancel_pending_transcript(store.get(job.id))
        assert database.get_transcript_or_raise(rec.id)["status"] == "processing"
        return True

    try:
        assert await owner.resume_checkpointed_transcription(rec.id)
        with patch.object(owner, "_retain_checkpoint_source", stop_again_before_ack):
            assert not await owner.cancel_transcript(rec.id)
        assert store.get(job.id).terminal_projection_pending
        assert await peer.resume_pending_jobs() == 0
        assert database.get_transcript_or_raise(rec.id)["status"] == "stopped"
        assert not store.get(job.id).terminal_projection_pending
        assert source.is_file()
    finally:
        peer.close_persistence_stores()
        owner.close_persistence_stores()
