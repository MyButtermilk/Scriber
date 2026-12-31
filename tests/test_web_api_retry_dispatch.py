import asyncio
import sqlite3
import threading
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
import pytest_asyncio

from src.data.job_store import JobStore, JobType
from src.web_api import ScriberWebController


@pytest_asyncio.fixture
async def controller(controller_database, offline_audio_inventory, monkeypatch):
    monkeypatch.setenv("SCRIBER_JOB_CONCURRENCY", "25")
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(db_path=controller_database))
    try:
        yield ctl
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
        ctl.shutdown()
        ctl.close_persistence_stores()


def _enqueue_retry(ctl, transcript_id, source, *, seconds=-30):
    source.touch()
    job = ctl._job_store.enqueue(
        transcript_id=transcript_id,
        job_id=f"job-{transcript_id}",
        job_type=JobType.FILE,
        payload={"path": str(source)},
    )
    assert ctl._job_store.mark_running(job.id)
    assert ctl._job_store.set_retry(job.id, retry_at=(datetime.now() + timedelta(seconds=seconds)).isoformat())
    return job.id


def test_large_exclusion_snapshot_is_bound_once_and_preserves_pending_order(tmp_path):
    store = JobStore(db_path=tmp_path / "jobs.db")
    try:
        busy = 'file-"eins",zwei'
        for key, transcript_id in [("a", busy), ("b", "second"), ("c", "third")]:
            store.enqueue(job_id=key, transcript_id=transcript_id, job_type=JobType.FILE)
        assert store.set_retry("a", retry_at=(datetime.now() - timedelta(seconds=30)).isoformat())
        excluded = (*(str(i) for i in range(1000)), busy)
        # Leave room for status, time, a single exclusion snapshot and limit.
        store._connect().setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 4)

        assert [job.id for job in store.list_pending(limit=1, excluded_transcript_ids=excluded)] == ["b"]
        assert store.seconds_until_next_retry(excluded_transcript_ids=excluded) is None
        assert [job.id for job in store.list_pending()] == ["a", "b", "c"]
        assert store.seconds_until_next_retry() == 0.0
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [2, 25])
async def test_registered_due_retry_does_not_rearm_itself(controller, tmp_path, monkeypatch, slots):
    ctl = controller
    ctl._job_concurrency_limit = slots
    _enqueue_retry(ctl, "busy", tmp_path / "busy.wav")
    ctl._register_task("busy", asyncio.create_task(asyncio.Event().wait()))
    delays = []
    monkeypatch.setattr(ctl, "_schedule_retry_scan", delays.append)

    assert await ctl.resume_pending_jobs() == 0
    assert delays == []


@pytest.mark.asyncio
async def test_busy_retry_does_not_consume_the_last_available_slot(controller, tmp_path, monkeypatch):
    ctl = controller
    ctl._job_concurrency_limit = 2
    _enqueue_retry(ctl, "busy", tmp_path / "busy.wav")
    _enqueue_retry(ctl, "ready", tmp_path / "ready.wav")
    ctl._register_task("busy", asyncio.create_task(asyncio.Event().wait()))
    schedule = Mock(return_value=True)
    monkeypatch.setattr(ctl, "_schedule_file_job", schedule)
    monkeypatch.setattr(ctl, "_schedule_retry_scan", Mock())

    assert await ctl.resume_pending_jobs() == 1
    schedule.assert_called_once()
    assert schedule.call_args.args[0].id == "ready"


@pytest.mark.asyncio
async def test_newly_registered_claim_does_not_mask_next_unowned_deadline(controller, tmp_path, monkeypatch):
    ctl = controller
    _enqueue_retry(ctl, "busy", tmp_path / "busy.wav")
    _enqueue_retry(ctl, "future", tmp_path / "future.wav", seconds=120)

    async def blocked_claim(transcript_id):
        assert transcript_id == "busy"
        await asyncio.Event().wait()

    monkeypatch.setattr(ctl, "_set_job_running_async", blocked_claim)
    delays = []
    monkeypatch.setattr(ctl, "_schedule_retry_scan", delays.append)

    assert await ctl.resume_pending_jobs() == 1
    assert not ctl._running_tasks["busy"].done()
    assert len(delays) == 1
    assert 0 < delays[0] <= 120


@pytest.mark.asyncio
async def test_registration_during_pending_read_is_rechecked_before_dispatch(controller, tmp_path, monkeypatch):
    ctl = controller
    _enqueue_retry(ctl, "late", tmp_path / "late.wav")
    loop = asyncio.get_running_loop()
    list_pending = ctl._job_store.list_pending
    registered = threading.Event()

    def register():
        ctl._register_task("late", asyncio.create_task(asyncio.Event().wait()))
        registered.set()

    def concurrent_read(**kwargs):
        jobs = list_pending(**kwargs)
        assert [job.transcript_id for job in jobs] == ["late"]
        loop.call_soon_threadsafe(register)
        # A read that ends first can resume the scan before the loop registers the task.
        assert registered.wait(5)
        return jobs

    schedule = Mock()
    monkeypatch.setattr(ctl._job_store, "list_pending", concurrent_read)
    monkeypatch.setattr(ctl, "_schedule_file_job", schedule)
    assert await ctl.resume_pending_jobs() == 0
    assert "late" in ctl._running_tasks
    schedule.assert_not_called()
    assert ctl._retry_scheduler.due_monotonic is None


@pytest.mark.asyncio
async def test_uncertain_due_retry_keeps_exact_read_backoff(controller, tmp_path, monkeypatch):
    ctl = controller
    job_id = _enqueue_retry(ctl, "uncertain", tmp_path / "uncertain.wav")
    ctl._uncertain_job_commits["uncertain"] = job_id
    monkeypatch.setattr(ctl._job_store, "get", Mock(side_effect=OSError("database unavailable")))
    delays = []
    monkeypatch.setattr(ctl, "_schedule_retry_scan", delays.append)

    assert await ctl.resume_pending_jobs() == 0
    assert delays == [ctl._job_retry_base_seconds]
    assert ctl._uncertain_job_commits["uncertain"] == job_id


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["list_pending", "seconds_until_next_retry"])
async def test_completion_during_empty_store_read_wakes_another_scan(controller, tmp_path, monkeypatch, lookup):
    ctl = controller
    source = tmp_path / "ready.wav"
    source.touch()
    ctl._job_store.enqueue(transcript_id="ready", job_type=JobType.FILE, payload={"path": str(source)})
    release_owner = asyncio.Event()
    owner = asyncio.create_task(release_owner.wait())
    ctl._register_task("ready", owner)
    loop = asyncio.get_running_loop()
    read_started = asyncio.Event()
    release_read = threading.Event()
    dispatched = asyncio.Event()
    read = getattr(ctl._job_store, lookup)

    def blocked_read(**kwargs):
        result = read(**kwargs)
        loop.call_soon_threadsafe(read_started.set)
        assert release_read.wait(timeout=5)
        return result

    def schedule(rec, path, *, resumed):
        assert (rec.id, path, resumed) == ("ready", source, True)
        dispatched.set()
        return True

    monkeypatch.setattr(ctl._job_store, lookup, blocked_read)
    monkeypatch.setattr(ctl, "_schedule_file_job", schedule)
    ctl._schedule_retry_scan(0.0)
    try:
        async with asyncio.timeout(5):
            await read_started.wait()
            assert not dispatched.is_set()
            release_owner.set()
            await owner
            assert "ready" not in ctl._running_tasks
            assert ctl._retry_scheduler.due_monotonic is not None
            release_read.set()
            await dispatched.wait()
    finally:
        release_read.set()
