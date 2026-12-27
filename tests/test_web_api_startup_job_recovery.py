"""Restart a real SQLite-backed controller, without remote providers or user data."""

import asyncio
import os
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from src import database, web_api, web_api_jobs_routes
from src.api.file_transcription_routes import FileUploadPlan
from src.api.upload_policy import file_upload_limits
from src.config import Config
from src.data.job_store import PROVIDER_REQUEST_RESULT_DURABLE, JobStatus, JobStore, JobType
from src.data.transcript_artifact_store import AttemptState, StageUnit
from src.data.transcription_part_store import source_sha256
from src.web_api import ScriberWebController, TranscriptRecord

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def restart(controller_database, offline_audio_inventory, monkeypatch):
    monkeypatch.setattr(Config, "AUTO_SUMMARIZE", False)
    forbidden = Mock(side_effect=AssertionError("Recovery must use the persisted local result"))
    for name in (
        "_create_scriber_pipeline_off_loop",
        "download_youtube_audio",
        "download_youtube_transcript",
        "prepare_provider_audio_file",
    ):
        monkeypatch.setattr(web_api, name, forbidden)
    current = None

    def open_controller(*, job_database=None):
        nonlocal current
        if current is not None:
            current.close_persistence_stores()
        database._close_all_connections()
        current = ScriberWebController(
            asyncio.get_running_loop(), job_store=JobStore(db_path=job_database or controller_database)
        )
        current._job_retry_base_seconds = 60.0
        current._job_retry_max_seconds = 120.0
        monkeypatch.setattr(current, "_broadcast_history_updated", AsyncMock())
        return current

    try:
        yield open_controller
    finally:
        if current is not None:
            await current.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
            current.shutdown()
            current.close_persistence_stores()
        forbidden.assert_not_called()


def _parent(key: str, *, kind="file", status="processing", step="Queued"):
    return TranscriptRecord(
        id=key,
        title="synthetic.wav",
        date="Today",
        status=status,
        type=kind,
        step=step,
        duration="--:--",
        language="en",
    )


def _paid_result(controller, key, *, duration_ms=5000, completed=False, kind="file", evidence=True):
    store = controller._job_store
    artifacts = controller._transcript_artifacts
    route = controller._freeze_background_provider_route(workload=kind, provider="soniox", language="en")
    database.save_transcript(_parent(key, kind=kind, step="Transcribing"))
    job = store.enqueue(
        transcript_id=key,
        job_id=key,
        job_type=JobType(kind),
        payload={"language": "en", "executionRoute": controller._job_execution_route(route)},
    )
    assert store.mark_running(job.id)
    assert store.mark_provider_request_may_be_committed(job.id)
    attempt = artifacts.create_attempt(transcript_id=key, workload=kind, attempt_id="paid-" + key)
    artifacts.persist_route_snapshot(attempt.id, route.snapshot_draft())

    def advance(state):
        nonlocal attempt
        attempt = artifacts.transition_attempt(
            attempt.id, expected_state=attempt.state, expected_version=attempt.state_version, new_state=state
        )

    for state in (AttemptState.RESOLVING_SOURCE, AttemptState.SOURCE_READY, AttemptState.TRANSCRIBING):
        advance(state)
    stage, attempt = artifacts.persist_stage_result(
        attempt.id,
        expected_version=attempt.state_version,
        transcript_text="Synthetic result.",
        units=(StageUnit(source_track="mix", start_ms=0, end_ms=duration_ms, text="Synthetic result."),),
        evidence={"sourceMediaDurationMs": duration_ms} if evidence else {},
    )
    assert store.mark_provider_result_durable(job.id, attempt_id=attempt.id)
    if completed:
        advance(AttemptState.CANONICALIZING)
        advance(AttemptState.COMMITTING)
        result = artifacts.commit_canonical_artifact(
            attempt.id,
            expected_attempt_version=attempt.state_version,
            expected_head_generation=attempt.expected_head_generation,
            segments=stage.units,
            duration=web_api._format_duration(duration_ms / 1000) if duration_ms < 1000 else "--:--",
        )
        assert result.artifact is not None
        return result.artifact.id
    return None


@pytest.mark.parametrize("evidence", [True, False], ids=["source-duration", "legacy-units"])
async def test_subsecond_completed_head_does_not_block_another_paid_result(restart, evidence):
    before = restart()
    artifact_id = _paid_result(before, "short", duration_ms=480, completed=True, evidence=evidence)
    _paid_result(before, "ready", kind="youtube")
    assert database.get_transcript("short")["duration"] == "00:00"

    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 1
    await asyncio.gather(*tuple(controller._running_tasks.values()))
    assert await controller.resume_pending_jobs() == 0
    assert controller._startup_running_job_ids == frozenset()
    assert controller._transcript_artifacts.get_head("short").artifact_id == artifact_id
    assert database.get_transcript("short")["duration"] == "00:00"
    assert database.get_transcript("ready")["duration"] == "00:05"
    for key in ("short", "ready"):
        job = controller._job_store.get(key)
        assert job.status == JobStatus.COMPLETED
        assert job.provider_request_state == PROVIDER_REQUEST_RESULT_DURABLE
        assert job.provider_result_attempt_id == "paid-" + key
        assert database.get_transcript(key)["status"] == "completed"


@pytest.mark.parametrize("failure", ["write", "conflict"])
async def test_pending_duration_repair_retries_only_original_job_after_other_results_settle(
    restart, monkeypatch, failure
):
    before = restart()
    artifact_id = _paid_result(before, "repair", completed=True)
    _paid_result(before, "ready")
    controller = restart()
    store = controller._job_store
    artifacts = controller._transcript_artifacts
    promote = artifacts.promote_completed_projection_duration
    attempts = []

    def interrupted(*args, **kwargs):
        attempts.append(args[0])
        if len(attempts) == 1:
            if failure == "write":
                raise sqlite3.OperationalError("synthetic busy")
            return False
        return promote(*args, **kwargs)

    monkeypatch.setattr(artifacts, "promote_completed_projection_duration", interrupted)
    assert await controller.resume_pending_jobs(recover_running=True) == 1
    await asyncio.gather(*tuple(controller._running_tasks.values()))
    assert attempts == ["repair"]
    assert store.get("ready").status == JobStatus.COMPLETED
    assert store.get("repair").status == JobStatus.RUNNING
    assert controller._startup_running_job_ids == frozenset({"repair"})
    assert database.get_transcript("repair")["duration"] == "--:--"

    # An immediate queue refill must neither spin on the failed row nor cancel
    # its delayed retry when there is no due queued work left.
    late = store.enqueue(transcript_id="late", job_type=JobType.FILE)
    assert store.mark_running(late.id)
    assert await controller.resume_pending_jobs() == 0
    assert attempts == ["repair"]
    assert controller._retry_scheduler.due_monotonic is not None
    controller._startup_running_retry_at = controller._loop.time()
    assert await controller.resume_pending_jobs() == 0
    assert attempts == ["repair", "repair"]
    assert controller._startup_running_job_ids == frozenset()
    assert store.get(late.id).status == JobStatus.RUNNING
    assert store.get("repair").status == JobStatus.COMPLETED
    assert database.get_transcript("repair")["duration"] == "00:05"
    assert artifacts.get_head("repair").artifact_id == artifact_id


async def test_duration_repair_wakes_normal_scheduler_without_any_queued_jobs(restart, monkeypatch):
    _paid_result(restart(), "repair", completed=True)
    controller = restart()
    controller._job_retry_base_seconds = 0.1
    artifacts = controller._transcript_artifacts
    promote = artifacts.promote_completed_projection_duration
    scan = controller.resume_pending_jobs
    retried = asyncio.Event()
    attempts = []

    def fail_once(*args, **kwargs):
        attempts.append(args[0])
        return len(attempts) > 1 and promote(*args, **kwargs)

    async def normal_retry(**kwargs):
        assert not kwargs["recover_running"]
        result = await scan(**kwargs)
        retried.set()
        return result

    monkeypatch.setattr(artifacts, "promote_completed_projection_duration", fail_once)
    monkeypatch.setattr(controller, "resume_pending_jobs", normal_retry)
    assert await scan(recover_running=True) == 0
    assert not controller._job_store.list_pending()
    await asyncio.wait_for(retried.wait(), timeout=5.0)
    assert attempts == ["repair", "repair"]
    assert controller._job_store.get("repair").status == JobStatus.COMPLETED
    assert not controller._startup_running_job_ids


async def test_short_result_still_requires_exact_route_before_job_cleanup(restart, controller_database):
    before = restart()
    artifact_id = _paid_result(before, "short", duration_ms=480, completed=True)
    with closing(sqlite3.connect(controller_database)) as conn, conn:
        conn.execute(
            "UPDATE jobs SET payload = json_set(payload, '$.executionRoute.language', 'de') WHERE id = 'short'"
        )
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert controller._job_store.get("short").status == JobStatus.RUNNING
    assert controller._startup_running_job_ids == frozenset({"short"})
    assert controller._transcript_artifacts.get_head("short").artifact_id == artifact_id
    assert database.get_transcript("short")["status"] == "completed"


async def test_terminal_mark_failure_yields_to_the_normal_exact_job_retry(restart, monkeypatch):
    before = restart()
    database.save_transcript(_parent("stop", status="stopped", step="Stopped by user"))
    job = before._job_store.enqueue(transcript_id="stop", job_type=JobType.FILE)
    assert before._job_store.mark_running(job.id)
    assert before._job_store.mark_provider_request_may_be_committed(job.id)
    _paid_result(before, "other", completed=True)

    controller = restart()
    store = controller._job_store
    original = store.mark_terminal_projection_pending
    attempts = []

    def flaky(job_id, **kwargs):
        if job_id == job.id:
            attempts.append(job_id)
            if len(attempts) < 3:  # Bound the regression even if the scanner keeps rereading.
                raise sqlite3.OperationalError("synthetic busy")
        return original(job_id, **kwargs)

    monkeypatch.setattr(store, "mark_terminal_projection_pending", flaky)
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert attempts == [job.id]
    assert store.get("other").status == JobStatus.COMPLETED
    assert store.get(job.id).status == JobStatus.RUNNING
    assert controller._uncertain_job_commits == {"stop": job.id}
    assert controller._retry_scheduler.due_monotonic is not None
    monkeypatch.setattr(store, "mark_terminal_projection_pending", original)
    assert await controller.resume_pending_jobs() == 0
    assert store.get(job.id).status == JobStatus.CANCELED
    assert not controller._uncertain_job_commits


@pytest.mark.parametrize("fenced", [False, True])
async def test_duration_retry_cannot_adopt_a_new_attempt_under_a_reused_job_id(restart, monkeypatch, fenced):
    _paid_result(restart(), "repair", completed=True)
    controller = restart()
    store = controller._job_store
    monkeypatch.setattr(
        controller._transcript_artifacts, "promote_completed_projection_duration", Mock(return_value=False)
    )
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert controller._startup_running_job_ids == frozenset({"repair"})
    assert store.delete_exact("repair", expected_transcript_id="repair")
    database.save_transcript(_parent("new", step="Transcribing"))
    replacement = store.enqueue(transcript_id="new", job_id="repair", job_type=JobType.FILE)
    assert store.mark_running(replacement.id)
    if fenced:
        assert store.mark_provider_request_may_be_committed(replacement.id)
    controller._startup_running_retry_at = controller._loop.time()
    assert await controller.resume_pending_jobs() == 0
    assert store.get(replacement.id).status == JobStatus.RUNNING
    assert database.get_transcript("new")["status"] == "processing"
    assert controller._startup_running_job_ids == frozenset()


async def test_duration_only_retry_does_not_schedule_a_worker_on_missing_parent_read(restart, monkeypatch):
    _paid_result(restart(), "repair", completed=True)
    controller = restart()
    with monkeypatch.context() as first:
        first.setattr(
            controller._transcript_artifacts, "promote_completed_projection_duration", Mock(return_value=False)
        )
        assert await controller.resume_pending_jobs(recover_running=True) == 0
    schedule = Mock()
    monkeypatch.setattr(controller, "_schedule_file_job", schedule)
    controller._startup_running_retry_at = controller._loop.time()
    with monkeypatch.context() as unavailable:
        unavailable.setattr(database, "get_transcript", Mock(return_value=None))
        assert await controller.resume_pending_jobs() == 0
    schedule.assert_not_called()
    assert controller._job_store.get("repair").status == JobStatus.RUNNING
    assert controller._startup_running_job_ids == frozenset({"repair"})
    controller._startup_running_retry_at = controller._loop.time()
    assert await controller.resume_pending_jobs() == 0
    assert controller._job_store.get("repair").status == JobStatus.COMPLETED
    schedule.assert_not_called()


_UPLOAD_ID = "ab" * 16


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("pause_at", ["parent_committed", "before_enqueue"])
async def test_peer_startup_cannot_sweep_a_live_admission(
    restart, controller_database, monkeypatch, split, kind, pause_at
):
    path = controller_database.with_name("jobs.db") if split else controller_database
    owner = restart(job_database=path)
    monkeypatch.setattr(owner, "_provider_candidates", Mock(return_value=["soniox"]))
    monkeypatch.setattr(web_api, "_validate_provider_ready", Mock())
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", Mock(return_value=4.0))
    loop = asyncio.get_running_loop()
    entered = loop.create_future()
    release = threading.Event()
    save = database.save_transcript
    enqueue = owner._job_store.enqueue

    def pause(key):
        loop.call_soon_threadsafe(entered.set_result, key)
        assert release.wait(10)

    def save_then_pause(record, **kwargs):
        result = save(record, **kwargs)
        pause(record["id"])
        return result

    def pause_then_enqueue(**kwargs):
        pause(kwargs["transcript_id"])
        return enqueue(**kwargs)

    if pause_at == "parent_committed":
        monkeypatch.setattr(database, "save_transcript", save_then_pause)
    else:
        monkeypatch.setattr(owner._job_store, "enqueue", pause_then_enqueue)

    observed = []

    async def work(rec, *args, **kwargs):
        observed.append((database.transcript_exists_or_raise(rec.id), not args or args[0].is_file()))

    monkeypatch.setattr(owner, f"_run_{kind}_transcription", work)
    if kind == "file":
        source = owner.file_upload_root / _UPLOAD_ID / "synthetic.wav"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"synthetic upload")
        route = owner._freeze_background_provider_route(workload="file", provider="soniox", language="en")
        plan = FileUploadPlan(route=route, limits=file_upload_limits("soniox", source_is_video=False))
        admission = owner.start_file_transcription(source, source.name, plan=plan, transcript_id=_UPLOAD_ID)
    else:
        admission = owner.start_youtube_transcription(
            {"url": "https://www.youtube.com/watch?v=synthetic01", "preferCaptions": False}
        )
    submit = asyncio.create_task(admission)
    peer = None
    try:
        try:
            key = await asyncio.wait_for(entered, timeout=5)
            assert database.transcript_exists_or_raise(key)
            assert owner._job_store.get_by_transcript_id(key) is None
            peer = ScriberWebController(loop, job_store=JobStore(db_path=path))
            peer._job_retry_base_seconds = 60.0
            assert await peer.resume_pending_jobs(recover_running=True) == 0
            assert database.transcript_exists_or_raise(key)
            if kind == "file":
                assert source.read_bytes() == b"synthetic upload"
            assert key in peer._startup_orphan_admissions
            assert peer._retry_scheduler.due_monotonic is not None
        finally:
            release.set()
            rec = await submit
            await asyncio.gather(*tuple(owner._running_tasks.values()))
        assert rec.id == key
        assert observed == [(True, True)]
        assert await peer._sweep_startup_background_admission_orphans(discover=False) == 0
        assert not peer._startup_orphan_admissions
        assert database.transcript_exists_or_raise(key)
    finally:
        if peer is not None:
            await peer.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
            peer.shutdown()
            peer.close_persistence_stores()


async def _interrupted_upload(controller, *, key=_UPLOAD_ID, step="Queued", name="synthetic.wav"):
    source = controller.file_upload_root / _UPLOAD_ID / name
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic upload")
    rec = _parent(key, step=step)
    rec.source_url = str(source)
    await controller._ensure_artifact_transcript_row(rec)
    assert database.get_transcript(key)["sourceUrl"] == ""
    assert controller._job_store.get_by_transcript_id(key) is None
    return source


async def test_ordinary_queued_job_skips_orphan_reservations(restart, monkeypatch):
    controller = restart()
    source = await _interrupted_upload(controller)
    controller._job_store.enqueue(
        job_id=_UPLOAD_ID, transcript_id=_UPLOAD_ID, job_type=JobType.FILE, payload={"path": str(source)}
    )
    reserve = Mock(side_effect=AssertionError("A committed job already proves ownership"))
    monkeypatch.setattr(web_api_jobs_routes, "_reserve_admission", reserve)
    monkeypatch.setattr(controller._job_store, "guard_orphan_upload", reserve)
    assert await controller._sweep_startup_background_admission_orphans(discover=True) == 0
    reserve.assert_not_called()
    assert not controller._startup_orphan_admissions
    assert source.read_bytes() == b"synthetic upload"


@pytest.mark.parametrize("split", [False, True])
async def test_startup_rechecks_youtube_job_committed_during_reservation(
    restart, controller_database, monkeypatch, split
):
    controller = restart(job_database=controller_database.with_name("jobs.db") if split else controller_database)
    rec = _parent(_UPLOAD_ID, kind="youtube")
    rec.source_url = "https://www.youtube.com/watch?v=synthetic01"
    await controller._ensure_artifact_transcript_row(rec)
    store = controller._job_store
    lookup = store.get_by_transcript_id

    def stale_lookup(key):
        assert lookup(key) is None
        store.enqueue(job_id=key, transcript_id=key, job_type=JobType.YOUTUBE, payload={})
        return None

    monkeypatch.setattr(store, "get_by_transcript_id", stale_lookup)
    assert await controller._sweep_startup_background_admission_orphans(discover=True) == 0
    assert database.transcript_exists_or_raise(rec.id)
    assert store.get(rec.id).status == JobStatus.QUEUED
    assert not controller._startup_orphan_admissions


@pytest.mark.parametrize("split", [False, True])
async def test_deferred_youtube_sweep_never_removes_a_replaced_parent(restart, controller_database, split):
    controller = restart(job_database=controller_database.with_name("jobs.db") if split else controller_database)
    rec = _parent(_UPLOAD_ID, kind="youtube")
    rec.source_url = "https://www.youtube.com/watch?v=synthetic01"
    async with controller._background_admission_guard(rec.id) as reserved:
        assert reserved
        await controller._ensure_artifact_transcript_row(rec)
        assert await controller._sweep_startup_background_admission_orphans(discover=True) == 0
        assert rec.id in controller._startup_orphan_admissions
    replacement = _parent(rec.id, kind="youtube", step="Completed", status="completed")
    replacement.content = "Completed by a different owner"
    database.save_transcript(replacement)
    assert await controller._sweep_startup_background_admission_orphans(discover=False) == 0
    assert database.get_transcript_or_raise(rec.id)["content"] == replacement.content
    assert not controller._startup_orphan_admissions


async def test_unavailable_admission_lock_preserves_upload_for_the_next_scan(restart, monkeypatch):
    source = await _interrupted_upload(restart())
    controller = restart()
    with monkeypatch.context() as unavailable:
        unavailable.setattr(web_api_jobs_routes, "_reserve_admission", Mock(side_effect=PermissionError("busy")))
        assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert database.transcript_exists_or_raise(_UPLOAD_ID)
    assert source.read_bytes() == b"synthetic upload"
    assert _UPLOAD_ID in controller._startup_orphan_admissions
    assert controller._retry_scheduler.due_monotonic is not None
    assert await controller.resume_pending_jobs() == 0
    assert not database.transcript_exists_or_raise(_UPLOAD_ID)
    assert not source.parent.exists()


async def test_cancelled_startup_keeps_the_reservation_until_the_delete_settles(restart, monkeypatch):
    controller = restart()
    rec = _parent(_UPLOAD_ID, kind="youtube")
    rec.source_url = "https://www.youtube.com/watch?v=synthetic01"
    await controller._ensure_artifact_transcript_row(rec)
    entered, finish = threading.Event(), threading.Event()
    delete = database.delete_transcript

    def paused_delete(key):
        entered.set()
        assert finish.wait(10)
        return delete(key)

    monkeypatch.setattr(database, "delete_transcript", paused_delete)
    sweep = asyncio.create_task(controller._sweep_startup_background_admission_orphans(discover=True))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        for _ in range(2):
            sweep.cancel()
            await asyncio.sleep(0)
        async with controller._background_admission_guard(rec.id) as reserved:
            assert not reserved
        assert not sweep.done()
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await sweep
    assert not database.transcript_exists_or_raise(rec.id)
    async with controller._background_admission_guard(rec.id) as reserved:
        assert reserved


@pytest.mark.parametrize("busy", [False, True])
async def test_cancel_while_claiming_an_upload_only_cleans_an_owned_source(
    restart, controller_database, monkeypatch, busy
):
    controller = restart()
    source = controller.file_upload_root / _UPLOAD_ID / "synthetic.wav"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"synthetic upload")
    reserve = web_api_jobs_routes._reserve_admission
    peer_release = reserve(controller_database, _UPLOAD_ID) if busy else None
    if busy:
        assert peer_release is not None
        await controller._ensure_artifact_transcript_row(_parent(_UPLOAD_ID))
    entered, finish = threading.Event(), threading.Event()

    def paused_reservation(*args):
        release = reserve(*args)
        entered.set()
        assert finish.wait(10)
        return release

    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", Mock(return_value=4.0))
    monkeypatch.setattr(web_api_jobs_routes, "_reserve_admission", paused_reservation)
    route = controller._freeze_background_provider_route(workload="file", provider="soniox", language="en")
    plan = FileUploadPlan(route=route, limits=file_upload_limits("soniox", source_is_video=False))
    submit = asyncio.create_task(
        controller.start_file_transcription(source, source.name, plan=plan, transcript_id=_UPLOAD_ID)
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        submit.cancel()
        await asyncio.sleep(0)
        assert not submit.done()
    finally:
        finish.set()
        try:
            with pytest.raises(asyncio.CancelledError):
                await submit
        finally:
            if peer_release is not None:
                peer_release()
    assert database.transcript_exists_or_raise(_UPLOAD_ID) is busy
    assert source.exists() is busy
    async with controller._background_admission_guard(_UPLOAD_ID) as reserved:
        assert reserved


@pytest.mark.parametrize("filename", ["synthetic.wav", "synthetic.webm"])
async def test_redacted_queued_orphan_loses_only_its_own_upload(restart, filename):
    before = restart()
    source = await _interrupted_upload(before, name=filename)
    sibling = before.file_upload_root / ("ba" * 16) / "synthetic.wav"
    sibling.parent.mkdir()
    sibling.write_bytes(b"other upload")

    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert not source.parent.exists()
    assert sibling.read_bytes() == b"other upload"
    assert not database.transcript_exists_or_raise(_UPLOAD_ID)
    assert not controller._startup_orphan_admissions
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert sibling.read_bytes() == b"other upload"


@pytest.mark.parametrize("fault", ["source", "parent"])
async def test_redacted_orphan_cleanup_failure_preserves_its_retry_owner(restart, monkeypatch, fault):
    source = await _interrupted_upload(restart())
    controller = restart()
    with monkeypatch.context() as interrupted:
        if fault == "source":
            unlink = Path.unlink

            def locked(path, *args, **kwargs):
                if path == source:
                    raise PermissionError("synthetic busy")
                return unlink(path, *args, **kwargs)

            interrupted.setattr(Path, "unlink", locked)
        else:
            interrupted.setattr(database, "delete_transcript", Mock(return_value=False))
        assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.exists() == (fault == "source")
    assert database.transcript_exists_or_raise(_UPLOAD_ID)
    assert _UPLOAD_ID in controller._startup_orphan_admissions
    assert controller._retry_scheduler.due_monotonic is not None
    assert await controller.resume_pending_jobs() == 0
    assert not source.parent.exists()
    assert not database.transcript_exists_or_raise(_UPLOAD_ID)


@pytest.mark.parametrize(
    "obstacle", ["new-parent", "new-job", "other-job", "checkpoint", "attempt", "asset", "other-asset"]
)
async def test_redacted_orphan_is_rechecked_against_durable_owners(restart, monkeypatch, obstacle):
    source = await _interrupted_upload(restart())
    controller = restart()
    store = controller._job_store
    original = store.get_by_transcript_id
    installed = []

    def change_after_initial_lookup(key):
        assert original(key) is None
        if obstacle == "new-parent":
            database.save_transcript(_parent(key, status="completed", step="Completed"))
        elif obstacle in {"attempt", "asset", "other-asset"}:
            artifacts = controller._transcript_artifacts
            if obstacle == "attempt":
                artifacts.create_attempt(transcript_id=key, workload="file", attempt_id="owns-stage")
            else:
                owner = "another-transcript" if obstacle == "other-asset" else key
                if owner != key:
                    database.save_transcript(_parent(owner, step="Transcribing"))
                artifacts.add_source_asset(
                    transcript_id=owner,
                    source_track="mix",
                    asset_kind="original",
                    purpose="processing_only",
                    relative_path=f"downloads/files/{key}/synthetic.wav",
                    sha256="a" * 64,
                    byte_count=source.stat().st_size,
                )
        else:
            owner = key if obstacle == "new-job" else "another-transcript"
            job = store.enqueue(
                transcript_id=owner,
                job_type=JobType.FILE,
                payload={} if obstacle == "checkpoint" else {"path": str(source).upper()},
            )
            assert store.mark_running(job.id)
            if obstacle == "checkpoint":
                route = controller._freeze_background_provider_route(workload="file", provider="soniox", language="en")
                checkpoint = store.transcription_checkpoint(
                    job_id=job.id,
                    source_digest=source_sha256(source),
                    source_path=source,
                    execution_route=controller._job_execution_route(route),
                )
                checkpoint._bind({"parts": [{"index": 1}]}, {"model": route.model})
        installed.append(key)
        return None

    monkeypatch.setattr(store, "get_by_transcript_id", change_after_initial_lookup)
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert installed == [_UPLOAD_ID]
    assert source.read_bytes() == b"synthetic upload"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)
    if obstacle == "new-parent":
        assert database.get_transcript(_UPLOAD_ID)["status"] == "completed"
    elif obstacle == "checkpoint":
        assert store.checkpoint_source_path(original("another-transcript").id) == source


@pytest.mark.parametrize("kind", ["workspace", "root", "nested"])
async def test_directory_link_never_transfers_orphan_ownership(restart, create_directory_link, kind):
    before = restart()
    source = await _interrupted_upload(before)
    root = before.file_upload_root
    if kind == "root":
        target = root.with_name("unrelated-files")
        root.rename(target)
        create_directory_link(root, target)
        protected = target / _UPLOAD_ID / source.name
    elif kind == "workspace":
        target = root / ("cd" * 16)
        source.parent.rename(target)
        create_directory_link(source.parent, target)
        protected = target / source.name
    else:
        target = root / ("cd" * 16)
        target.mkdir()
        protected = target / source.name
        protected.write_bytes(b"synthetic upload")
        create_directory_link(source.parent / "other", target)
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert protected.read_bytes() == b"synthetic upload"
    assert source.read_bytes() == b"synthetic upload"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)


@pytest.mark.parametrize(
    "key,step", [("../files/" + _UPLOAD_ID, "Queued"), (_UPLOAD_ID + "/.", "Queued"), (_UPLOAD_ID, "Queued (resumed)")]
)
async def test_stale_step_or_noncanonical_upload_id_cannot_claim_a_directory(restart, key, step):
    source = await _interrupted_upload(restart(), key=key, step=step)
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.read_bytes() == b"synthetic upload"
    assert database.transcript_exists_or_raise(key)


async def test_unrelated_file_in_orphan_workspace_prevents_any_removal(restart):
    source = await _interrupted_upload(restart())
    unrelated = source.with_name("unrelated.txt")
    unrelated.write_bytes(b"keep")
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.read_bytes() == b"synthetic upload"
    assert unrelated.read_bytes() == b"keep"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)


@pytest.mark.parametrize("separate", [False, True], ids=["shared", "separate"])
async def test_orphan_cleanup_reserves_both_writers_through_parent_removal(
    restart, controller_database, monkeypatch, separate
):
    jobs = controller_database.with_name("jobs.db") if separate else controller_database
    source = await _interrupted_upload(restart(job_database=jobs))
    controller = restart(job_database=jobs)
    unlink = Path.unlink
    delete = database.delete_transcript
    phases = []

    def check_reserved(phase):
        # A competing writer cannot enqueue this upload or replace its parent
        # while the directory is being removed. Never block waiting for it.
        for path in {controller_database, jobs}:
            with closing(sqlite3.connect(path, timeout=0)) as writer, pytest.raises(sqlite3.OperationalError) as error:
                writer.execute("BEGIN IMMEDIATE")
            assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        phases.append(phase)

    def verify_unlink(path, *args, **kwargs):
        if path == source:
            check_reserved("source")
        return unlink(path, *args, **kwargs)

    def verify_delete(key):
        check_reserved("parent")
        return delete(key)

    monkeypatch.setattr(Path, "unlink", verify_unlink)
    monkeypatch.setattr(database, "delete_transcript", verify_delete)
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert phases == ["source", "parent"]
    assert not source.parent.exists()
    assert not database.transcript_exists_or_raise(_UPLOAD_ID)


async def test_orphan_changed_while_waiting_for_reservation_is_preserved(restart, monkeypatch):
    source = await _interrupted_upload(restart())
    controller = restart()
    guard = controller._job_store.guard_orphan_upload

    @contextmanager
    def changed(*args, **kwargs):
        source.write_bytes(b"new content under the same name")
        with guard(*args, **kwargs) as owned:
            yield owned

    monkeypatch.setattr(controller._job_store, "guard_orphan_upload", changed)
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.read_bytes() == b"new content under the same name"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)


async def test_orphan_with_a_second_hard_link_is_preserved(restart):
    source = await _interrupted_upload(restart())
    external = source.parent.parent / "other.wav"
    external.hardlink_to(source)
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.read_bytes() == external.read_bytes() == b"synthetic upload"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)


async def test_explicit_legacy_path_cannot_claim_a_sibling_upload(restart):
    before = restart()
    source = await _interrupted_upload(before)
    other = before.file_upload_root / ("ba" * 16) / "synthetic.wav"
    other.parent.mkdir()
    other.write_bytes(b"other owner")
    stale = database.get_transcript(_UPLOAD_ID)
    stale["sourceUrl"] = str(other)
    database.save_transcript(stale)
    assert database.load_interrupted_imports()[0]["sourceUrl"] == str(other)
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.read_bytes() == b"synthetic upload"
    assert other.read_bytes() == b"other owner"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)


async def test_upload_newer_than_its_saved_admission_is_not_an_orphan(restart):
    source = await _interrupted_upload(restart())
    source.write_bytes(b"new owner under the original filename")
    modified = source.stat().st_mtime + 60
    os.utime(source, (modified, modified))
    controller = restart()
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert source.read_bytes() == b"new owner under the original filename"
    assert database.transcript_exists_or_raise(_UPLOAD_ID)


async def test_another_job_can_reference_the_upload_through_a_directory_link(restart, create_directory_link):
    source = await _interrupted_upload(restart())
    controller = restart()
    alias = controller.file_upload_root / ("ba" * 16)
    create_directory_link(alias, source.parent)
    through_link = alias / source.name
    job = controller._job_store.enqueue(
        transcript_id=alias.name, job_type=JobType.FILE, payload={"path": str(through_link)}
    )
    assert controller._job_store.mark_running(job.id)
    assert await controller.resume_pending_jobs(recover_running=True) == 0
    assert through_link.read_bytes() == b"synthetic upload"
    assert controller._job_store.get(job.id).status == JobStatus.RUNNING
    assert database.transcript_exists_or_raise(_UPLOAD_ID)
