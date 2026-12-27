"""A confirmed queue entry without a local runner must not shadow a peer's durable history."""

import asyncio
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
from test_web_api_checkpoint_resume import failed_checkpoint_job
from test_web_api_queued_control import control_request

from src import database, web_api
from src.api import transcript_routes
from src.api.file_transcription_routes import FileUploadPlan
from src.api.upload_policy import file_upload_limits
from src.data.job_store import JobStatus, JobStore
from src.web_api import ScriberWebController

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=["shared", "split"])
async def open_controller(request, controller_database, offline_audio_inventory, monkeypatch):
    path = controller_database if request.param == "shared" else controller_database.with_name("jobs.db")
    monkeypatch.setattr(web_api.Config, "AUTO_SUMMARIZE", False)
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", Mock(return_value=4.0))
    monkeypatch.setattr(web_api, "_validate_provider_ready", Mock())
    monkeypatch.setattr(ScriberWebController, "_provider_candidates", Mock(return_value=["soniox"]))
    monkeypatch.setattr(ScriberWebController, "_schedule_retry_scan", Mock())
    work = AsyncMock(side_effect=AssertionError("No transcription work expected"))
    monkeypatch.setattr(ScriberWebController, "_run_file_transcription", work)
    monkeypatch.setattr(ScriberWebController, "_run_youtube_transcription", work)
    controllers = []

    def create(controller=None):
        if controller is None:
            controller = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(path))
        controllers.append(controller)
        controller._job_concurrency_limit = 1
        monkeypatch.setattr(controller, "_broadcast_history_updated", AsyncMock())
        return controller

    try:
        yield create
    finally:
        for controller in controllers:
            await controller.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
            controller.shutdown()
            controller.close_persistence_stores()
        work.assert_not_awaited()


async def _submit_uncertain(owner, kind):
    enqueue = owner._job_store.enqueue

    def after_commit(**kwargs):
        enqueue(**kwargs)
        raise sqlite3.OperationalError("uncertain write")

    with (
        patch.object(owner._job_store, "enqueue", side_effect=after_commit),
        patch.object(owner._job_store, "get", side_effect=sqlite3.OperationalError("uncertain read")),
    ):
        if kind == "youtube":
            rec = await owner.start_youtube_transcription(
                {"url": "https://www.youtube.com/watch?v=synthetic01", "preferCaptions": False}
            )
        else:
            key = "a" * 32
            source = owner.file_upload_root / key / "sample.mp3"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"synthetic upload")
            route = owner._freeze_background_provider_route(workload="file", provider="soniox", language="en")
            plan = FileUploadPlan(route=route, limits=file_upload_limits("soniox", source_is_video=False))
            rec = await owner.start_file_transcription(source, source.name, plan=plan, transcript_id=key)
    assert rec.to_submission()["admissionPending"] is True
    assert owner._uncertain_job_commits[rec.id] == rec.id
    assert owner._job_store.get(rec.id).status == JobStatus.QUEUED
    return rec


async def _control(peer, key, action, *, expected=200):
    endpoint = transcript_routes.stop_transcript if action == "cancel" else transcript_routes.delete_transcript
    assert (await endpoint(control_request(peer, key, action))).status == expected


async def _statuses(controller, key):
    detail = await controller.get_transcript(key)
    status = await controller.transcript_status(key)
    recovery = await controller.transcript_recovery(key)
    listing = await controller.list_transcripts()
    item = next((entry for entry in listing["items"] if entry["id"] == key), None)
    return (
        detail and detail["status"],
        status and status["status"],
        recovery and recovery.status,
        item and item["status"],
    )


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("action", ["cancel", "delete"])
async def test_peer_finishes_after_admission_read_while_owner_is_full(open_controller, kind, action):
    owner, peer = open_controller(), open_controller()
    rec = await _submit_uncertain(owner, kind)
    validate = owner._is_current_admission

    async def finish_after_read(job):
        assert await validate(job)
        await _control(peer, rec.id, action)
        return True

    with (
        patch.object(owner, "_is_current_admission", finish_after_read),
        patch.dict(owner._running_tasks, occupied=asyncio.current_task()),
    ):
        assert await owner.resume_pending_jobs() == 0
    for _ in range(2):
        assert await owner.resume_pending_jobs() == 0
    expected = ("stopped" if action == "cancel" else None,) * 4
    assert await _statuses(owner, rec.id) == await _statuses(peer, rec.id) == expected
    assert rec.id not in owner._uncertain_job_commits
    assert rec.id not in owner._job_ids_by_transcript
    assert not owner.has_transcript_record(rec.id)
    owner._broadcast_history_updated.assert_any_await(record=None, reason="job_reconciled")


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("action", ["cancel", "delete"])
@pytest.mark.parametrize("receipt", [JobStatus.QUEUED, JobStatus.RUNNING])
async def test_waiting_control_must_not_cancel_a_foreign_runner(open_controller, kind, action, receipt):
    owner, peer = open_controller(), open_controller()
    rec = await _submit_uncertain(owner, kind)
    observed = asyncio.Event()
    release = asyncio.Event()
    started = asyncio.Event()
    finish = asyncio.Event()
    adopt = owner._adopt_exact_uncertain_job

    async def hold_receipt(job):
        if not observed.is_set():
            assert job.status == receipt
            observed.set()
            await release.wait()
        return await adopt(job)

    async def hold_runner(*args, **kwargs):
        started.set()
        await finish.wait()

    async def claim():
        assert await peer.resume_pending_jobs() == 1
        await started.wait()

    with (
        patch.object(owner, "_adopt_exact_uncertain_job", hold_receipt),
        patch.object(owner, "_cancel_cached_admission", wraps=owner._cancel_cached_admission) as guarded,
        patch.object(peer, f"_run_{kind}_transcription", hold_runner),
    ):
        async with asyncio.timeout(5):
            if receipt == JobStatus.RUNNING:
                await claim()
            scan = asyncio.create_task(owner.resume_pending_jobs())
            request = None
            try:
                await observed.wait()
                if receipt == JobStatus.QUEUED:
                    await claim()
                else:
                    # The bounded ID cache can evict an admission without a runner.
                    owner._job_ids_by_transcript.pop(rec.id, None)
                before = peer._job_store.get(rec.id)
                assert before.status == JobStatus.RUNNING
                request = asyncio.create_task(
                    _control(owner, rec.id, action, expected=409 if action == "delete" else 400)
                )
                await asyncio.sleep(0)
                assert rec.id in owner._background_job_cancel_requests
                release.set()
                await scan
                await request
                guarded.assert_awaited_once_with(rec)
                assert await owner.resume_pending_jobs() == 0
                assert rec.id not in owner._uncertain_job_commits
                assert not owner.has_transcript_record(rec.id)
                assert not peer._running_tasks[rec.id].done()
                assert peer._job_store.get(rec.id) == before
                assert database.get_transcript_or_raise(rec.id)["status"] == "processing"
                if kind == "file":
                    assert Path(rec.source_url).is_file()
            finally:
                release.set()
                finish.set()
                tasks = [scan, *peer._running_tasks.values()]
                if request is not None:
                    tasks.append(request)
                await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("kind", ["file", "youtube"])
async def test_stop_waiting_for_adoption_cannot_dispatch_during_a_double_write_outage(open_controller, kind):
    owner = open_controller()
    rec = await _submit_uncertain(owner, kind)
    validate = owner._is_current_admission
    request = None

    async def stop_after_read(job):
        nonlocal request
        assert await validate(job)
        request = asyncio.create_task(_control(owner, rec.id, "cancel", expected=503))
        await asyncio.sleep(0)
        assert rec.id in owner._background_job_cancel_requests
        return True

    with (
        patch.object(
            owner._job_store, "mark_terminal_projection_pending", side_effect=sqlite3.OperationalError("busy")
        ),
        patch.object(owner._job_store, "project_inactive_parent", side_effect=sqlite3.OperationalError("busy")),
        patch.object(owner._job_store, "cancel_pending_transcript", side_effect=sqlite3.OperationalError("busy")),
        patch.object(owner, f"_schedule_{kind}_job") as schedule,
    ):
        with patch.object(owner, "_is_current_admission", stop_after_read):
            assert await owner.resume_pending_jobs() == 0
        assert request is not None
        await request
        assert await owner.resume_pending_jobs() == 0
        schedule.assert_not_called()
        assert owner._job_store.get(rec.id).status == JobStatus.QUEUED
    assert await owner.resume_pending_jobs() == 0
    assert owner._job_store.get(rec.id).status == JobStatus.CANCELED
    assert not owner._pending_retry_cancels and not owner._uncertain_job_commits
    assert await _statuses(owner, rec.id) == ("stopped",) * 4


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("wait_for", ["capacity", "deadline"])
async def test_confirmed_waiting_admission_is_loaded_again_when_ready(open_controller, kind, wait_for):
    owner = open_controller()
    rec = await _submit_uncertain(owner, kind)
    owner._schedule_retry_scan.reset_mock()
    if wait_for == "deadline":
        retry_at = (datetime.now() + timedelta(minutes=5)).isoformat()
        assert owner._job_store.set_retry(rec.id, retry_at=retry_at)
        assert await owner.resume_pending_jobs() == 0
        assert 0 < owner._schedule_retry_scan.call_args.args[0] <= 300
    else:
        release = asyncio.Event()
        occupied = asyncio.create_task(release.wait())
        owner._register_task("occupied", occupied)
        try:
            assert await owner.resume_pending_jobs() == 0
        finally:
            release.set()
            await occupied
        owner._schedule_retry_scan.assert_called_with(0.0)
    assert not owner.has_transcript_record(rec.id)
    assert rec.id not in owner._job_ids_by_transcript
    assert rec.id not in owner._uncertain_job_commits
    assert await _statuses(owner, rec.id) == ("processing",) * 4
    assert "admissionPending" not in await owner.get_transcript(rec.id)
    if wait_for == "deadline":
        assert owner._job_store.set_retry(rec.id, retry_at="")
    with patch.object(owner, f"_schedule_{kind}_job", return_value=True) as schedule:
        assert await owner.resume_pending_jobs() == 1
    schedule.assert_called_once()
    assert schedule.call_args.args[0].id == rec.id
    assert owner._job_ids_by_transcript[rec.id] == rec.id


@pytest.mark.parametrize("action", ["cancel", "delete"])
@pytest.mark.parametrize("lost_ack", [False, True])
async def test_accepted_checkpoint_without_capacity_cannot_mask_peer_control(open_controller, action, lost_ack):
    peer = open_controller()
    owner, store, _, rec, _, route = await failed_checkpoint_job(peer._job_store._db_path)
    open_controller(owner)
    owner._add_to_history(rec)
    project = store.project_checkpoint_resume

    def reopen(*args, **kwargs):
        assert project(*args, **kwargs)
        if lost_ack:
            raise sqlite3.OperationalError("lost confirmation after commit")
        return True

    with (
        patch.object(store, "project_checkpoint_resume", side_effect=reopen),
        patch.object(owner, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
        patch.dict(owner._running_tasks, occupied=asyncio.current_task()),
    ):
        assert await owner.resume_checkpointed_transcription(rec.id)
        assert not owner.has_transcript_record(rec.id)
        assert rec.id not in owner._job_ids_by_transcript
        owner._broadcast_history_updated.assert_any_await(record=None, reason="resumed")
        await _control(peer, rec.id, action)
    assert await owner.resume_pending_jobs() == 0
    expected = ("stopped" if action == "cancel" else None,) * 4
    assert await _statuses(owner, rec.id) == await _statuses(peer, rec.id) == expected


@pytest.mark.parametrize("kind", ["file", "youtube", "checkpoint"])
async def test_uncached_stop_recovers_after_a_write_outage_without_replaying_work(open_controller, kind):
    peer = open_controller()
    if kind == "checkpoint":
        owner, store, job, rec, source, route = await failed_checkpoint_job(peer._job_store._db_path)
        open_controller(owner)
        with (
            patch.object(owner, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
            patch.dict(owner._running_tasks, occupied=asyncio.current_task()),
        ):
            assert await owner.resume_checkpointed_transcription(rec.id)
    else:
        owner = open_controller()
        rec = await _submit_uncertain(owner, kind)
        with patch.dict(owner._running_tasks, occupied=asyncio.current_task()):
            assert await owner.resume_pending_jobs() == 0
    assert not owner.has_transcript_record(rec.id)
    queued = peer._job_store.get_by_transcript_id(rec.id)
    assert queued.status == JobStatus.QUEUED
    with (
        patch.object(owner._job_store, "cancel_pending_transcript", side_effect=sqlite3.OperationalError("busy")),
        patch.object(owner._job_store, "project_inactive_parent", side_effect=sqlite3.OperationalError("busy")),
    ):
        await _control(owner, rec.id, "cancel", expected=503)
        assert await owner.resume_pending_jobs() == 0
        assert rec.id in owner._pending_retry_cancels
        assert peer._job_store.get(queued.id) == queued
    for _ in range(2):
        assert await owner.resume_pending_jobs() == 0
    assert not owner._pending_retry_cancels
    assert not owner._running_tasks
    stopped = peer._job_store.get(queued.id)
    assert stopped.status == JobStatus.CANCELED
    assert stopped.attempts == queued.attempts
    assert await _statuses(owner, rec.id) == await _statuses(peer, rec.id) == ("stopped",) * 4
    if kind == "checkpoint":
        assert source.is_file() and store.has_transcription_checkpoint(job.id)
        assert (await owner.transcript_recovery(rec.id)).resume_available


async def _unprojected_checkpoint(open_controller):
    peer = open_controller()
    owner, store, job, rec, source, route = await failed_checkpoint_job(peer._job_store._db_path)
    open_controller(owner)
    with (
        patch.object(owner, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
        patch.dict(owner._running_tasks, occupied=asyncio.current_task()),
        patch.object(store, "project_checkpoint_resume", side_effect=sqlite3.OperationalError("history unavailable")),
    ):
        assert await owner.resume_checkpointed_transcription(rec.id)
    assert not owner.has_transcript_record(rec.id)
    assert store.get(job.id).payload.get("checkpointResumeFrom")
    return owner, peer, store, job, rec, source


@pytest.mark.parametrize("failure", ["mark_terminal_projection_pending", "revoke_unprojected_resume"])
async def test_unprojected_checkpoint_can_still_be_revoked_while_full(open_controller, failure):
    owner, peer, store, job, rec, source = await _unprojected_checkpoint(open_controller)
    with patch.object(store, failure, side_effect=sqlite3.OperationalError("queue busy")):
        if failure == "revoke_unprojected_resume":
            await _control(owner, rec.id, "cancel", expected=503)
            assert await owner.resume_pending_jobs() == 0
            assert rec.id in owner._pending_retry_cancels
        else:
            await _control(owner, rec.id, "cancel")
            assert "checkpointResumeFrom" not in store.get(job.id).payload
    for _ in range(2):
        assert await owner.resume_pending_jobs() == 0
    final = store.get(job.id)
    assert "checkpointResumeFrom" not in final.payload
    assert final.status == JobStatus.FAILED
    assert final.attempts == 1
    assert not owner._uncertain_job_commits and not owner._pending_retry_cancels
    assert source.is_file() and store.has_transcription_checkpoint(job.id)
    assert await _statuses(owner, rec.id) == await _statuses(peer, rec.id) == ("failed",) * 4
    assert (await owner.transcript_recovery(rec.id)).resume_available


async def test_unprojected_stop_loses_if_a_peer_consumes_the_reopen_first(open_controller):
    owner, peer, store, job, rec, source = await _unprojected_checkpoint(open_controller)
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    revoke = store.revoke_unprojected_resume

    def pause(current):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return revoke(current)

    with patch.object(store, "revoke_unprojected_resume", pause):
        request = asyncio.create_task(owner.cancel_transcript(rec.id))
        try:
            await asyncio.wait_for(started.wait(), 5)
            parent = peer._record_from_persisted_data(database.get_transcript_or_raise(rec.id))
            assert await peer._reopen_checkpoint_parent(parent, job.id)
            consumed = store.get(job.id)
            assert consumed.status == JobStatus.QUEUED and "checkpointResumeFrom" not in consumed.payload
        finally:
            release.set()
            canceled = await request
    assert not canceled
    assert store.get(job.id) == consumed
    assert source.is_file() and store.has_transcription_checkpoint(job.id)
    assert await _statuses(owner, rec.id) == ("processing",) * 4


async def test_unprojected_stop_rejects_a_different_terminal_revision(open_controller):
    owner, _, store, job, rec, source = await _unprojected_checkpoint(open_controller)
    queued = store.get(job.id)
    database.save_transcript(replace(rec, updated_at="2035-02-01T04:05:06", content="new failure"))
    assert not await owner.cancel_transcript(rec.id)
    assert store.get(job.id) == queued
    assert database.get_transcript_or_raise(rec.id)["content"] == "new failure"
    assert source.is_file() and store.has_transcription_checkpoint(job.id)


async def test_older_job_taking_the_last_slot_does_not_leave_a_cached_checkpoint(open_controller, tmp_path):
    peer = open_controller()
    older = tmp_path / "earlier.wav"
    older.touch()
    peer._job_store.enqueue(job_id="first", transcript_id="first", job_type="file", payload={"path": str(older)})
    owner, _, _, rec, _, route = await failed_checkpoint_job(peer._job_store._db_path)
    open_controller(owner)

    def occupy(record, path, *, resumed):
        assert (record.id, path, resumed) == ("first", older, True)
        owner._register_task(record.id, asyncio.create_task(asyncio.Event().wait()))
        return True

    with (
        patch.object(owner, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
        patch.object(owner, "_schedule_file_job", occupy),
    ):
        assert await owner.resume_checkpointed_transcription(rec.id)
    assert set(owner._running_tasks) == {"first"}
    await _control(peer, rec.id, "cancel")
    assert await _statuses(owner, rec.id) == ("stopped",) * 4
