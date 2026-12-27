"""Reconcile paid File and YouTube results with independent SQLite-backed controllers."""

import asyncio
import sqlite3
import threading
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from test_web_api_job_resume import _DURABLE_TRANSCRIPT_TEXT, _persist_provider_result
from test_web_api_startup_job_recovery import _paid_result, _parent

from src import database, web_api
from src.data.job_store import JobStatus, JobStore, JobType
from src.data.transcript_artifact_store import AttemptState

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=["shared", "split"])
async def open_controller(request, controller_database, offline_audio_inventory, monkeypatch):
    path = controller_database if request.param == "shared" else controller_database.with_name("jobs.db")
    monkeypatch.setattr(web_api.Config, "AUTO_SUMMARIZE", False)
    remote = Mock(side_effect=AssertionError("Only the stored result may be used"))
    for name in (
        "_validate_provider_ready",
        "_create_scriber_pipeline_off_loop",
        "prepare_provider_audio_file",
        "download_youtube_audio",
        "download_youtube_transcript",
    ):
        monkeypatch.setattr(web_api, name, remote)
    controllers = []

    def create():
        controller = web_api.ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(path))
        controllers.append(controller)
        monkeypatch.setattr(controller, "_broadcast_history_updated", AsyncMock())
        monkeypatch.setattr(controller, "_schedule_retry_scan", Mock())
        controller._job_concurrency_limit = 1
        controller._job_retry_base_seconds = 60.0
        controller._job_retry_max_seconds = 120.0
        return controller

    try:
        yield create
    finally:
        for controller in controllers:
            await controller.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
            controller.shutdown()
            controller.close_persistence_stores()
        remote.assert_not_called()


def _seed_result(controller, key, kind, bound, monkeypatch):
    with monkeypatch.context() as interrupted:
        if not bound:
            # A crash can leave a unique verified stage before its job binding commits.
            interrupted.setattr(controller._job_store, "mark_provider_result_durable", Mock(return_value=True))
        _paid_result(controller, key, kind=kind)
    assert controller._job_store.get(key).has_durable_result == bound


def _assert_recovered(controller, key):
    job = controller._job_store.get(key)
    assert job.has_durable_result and job.status == JobStatus.COMPLETED
    assert job.provider_result_attempt_id == "paid-" + key
    assert job.attempts == 2  # Original request plus exactly one local completion.
    attempt = controller._transcript_artifacts.require_attempt(job.provider_result_attempt_id)
    assert attempt.state == AttemptState.COMPLETED
    parent = database.get_transcript_or_raise(key)
    assert parent["status"] == "completed" and "Synthetic result." in parent["content"]


def _request_in_flight(controller):
    database.save_transcript(_parent("inflight", step="Transcribing"))
    route = controller._freeze_background_provider_route(workload="file", provider="soniox", language="en")
    store = controller._job_store
    job = store.enqueue(
        transcript_id="inflight",
        job_id="inflight",
        job_type=JobType.FILE,
        payload={"language": "en", "executionRoute": controller._job_execution_route(route)},
    )
    assert store.mark_running(job.id)
    assert store.mark_provider_request_may_be_committed(job.id)
    return route


async def test_live_binding_wins_before_the_unknown_outcome_write(open_controller, monkeypatch):
    peer = open_controller()
    route = _request_in_flight(peer)
    stale = open_controller()
    claim = stale._job_store.fail_unknown_provider_outcome
    winners = []

    def arrive(expected, **kwargs):
        # The scanner has already looked for evidence. The live owner publishes
        # its stage before the scanner can acquire the writer.
        assert not expected.provider_result_attempt_id
        attempt = _persist_provider_result(peer, transcript_id="inflight", route=route, attempt_id="paid-inflight")
        assert peer._job_store.mark_provider_result_durable(expected.id, attempt_id=attempt.id)
        winners.append(peer._job_store.get(expected.id))
        return claim(expected, **kwargs)

    monkeypatch.setattr(stale._job_store, "fail_unknown_provider_outcome", arrive)
    assert await stale.resume_pending_jobs(recover_running=True) == 0
    assert winners == [stale._job_store.get("inflight")]
    assert database.get_transcript_or_raise("inflight")["status"] == "processing"
    assert all(call.kwargs.get("reason") != "job_failed" for call in stale._broadcast_history_updated.await_args_list)

    restarted = open_controller()
    assert await restarted.resume_pending_jobs(recover_running=True) == 1
    await asyncio.gather(*tuple(restarted._running_tasks.values()))
    job = restarted._job_store.get("inflight")
    assert job.status == JobStatus.COMPLETED and job.attempts == 2
    assert job.has_durable_result and job.provider_result_attempt_id == "paid-inflight"
    assert _DURABLE_TRANSCRIPT_TEXT in database.get_transcript_or_raise("inflight")["content"]


async def test_unknown_outcome_intent_precedes_history_and_survives_parent_outage(open_controller, monkeypatch):
    _request_in_flight(open_controller())
    scanner = open_controller()
    store = scanner._job_store
    writes = []

    async def unavailable(record):
        writes.append(store.get(record.id))
        return False

    monkeypatch.setattr(scanner, "_transition_terminal_parent_to_db_async", unavailable)
    assert await scanner.resume_pending_jobs(recover_running=True) == 0
    assert writes and all(job.status == JobStatus.FAILED and job.terminal_projection_pending for job in writes)
    assert database.get_transcript_or_raise("inflight")["status"] == "processing"
    restarted = open_controller()
    assert await restarted.resume_pending_jobs(recover_running=True) == 0
    job = store.get("inflight")
    assert job.status == JobStatus.FAILED and job.attempts == 1 and not job.terminal_projection_pending
    parent = database.get_transcript_or_raise("inflight")
    assert parent["status"] == "failed" and parent["step"] == "Failed"
    assert "automatic replay was disabled" in parent["mediaError"]
    assert not parent["content"]


@pytest.mark.parametrize("outcome", ["paid", "unknown", "not-started"])
async def test_startup_preserves_superseded_requests_and_current_history(open_controller, outcome):
    peer = open_controller()
    if outcome == "paid":
        _paid_result(peer, "inflight")
    else:
        _request_in_flight(peer)
        if outcome == "not-started":
            assert peer._job_store.mark_provider_request_safe_to_retry("inflight")
    stale = open_controller()
    store = peer._job_store
    original = store.get("inflight")
    newer = store.enqueue(transcript_id="inflight", job_id="newer", job_type=JobType.FILE)
    assert store.mark_running(newer.id)
    winner = store.get_by_transcript_id("inflight")
    assert winner.id == newer.id
    assert await stale.resume_pending_jobs(recover_running=True) == 0
    assert store.get(newer.id) == winner
    assert store.get("inflight") == original
    assert database.get_transcript_or_raise("inflight")["status"] == "processing"


@pytest.mark.parametrize("paid", [True, False], ids=["paid", "unknown"])
async def test_rejected_outcome_write_keeps_the_exact_request_for_retry(open_controller, paid):
    seed = open_controller()
    if paid:
        _paid_result(seed, "inflight")
    else:
        _request_in_flight(seed)
    scanner = open_controller()
    store = scanner._job_store
    original = store.get("inflight")
    with closing(sqlite3.connect(store._db_path, isolation_level=None)) as connection:
        connection.execute("CREATE TRIGGER reject_outcome BEFORE UPDATE ON jobs BEGIN SELECT RAISE(IGNORE); END")
        assert await scanner.resume_pending_jobs(recover_running=True) == 0
        assert store.get("inflight") == original
        assert database.get_transcript_or_raise("inflight")["status"] == "processing"
        assert scanner._startup_running_retry_at is not None
        connection.execute("DROP TRIGGER reject_outcome")
    scanner._startup_running_retry_at = scanner._loop.time()
    assert await scanner.resume_pending_jobs() == int(paid)
    if paid:
        await asyncio.gather(*tuple(scanner._running_tasks.values()))
        _assert_recovered(scanner, "inflight")
    else:
        assert store.get("inflight").status == JobStatus.FAILED
        assert "automatic replay was disabled" in database.get_transcript_or_raise("inflight")["mediaError"]


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "stage-only"])
async def test_busy_paid_result_read_preserves_the_job_and_retries_locally(open_controller, monkeypatch, kind, bound):
    seed = open_controller()
    _seed_result(seed, "busy", kind, bound, monkeypatch)
    _paid_result(seed, "other")
    controller = open_controller()
    store = controller._job_store
    original = store.get("busy")
    read = controller._transcript_artifacts.get_recovery_bundle
    reads = []

    def busy_once(attempt_id):
        if attempt_id == "paid-busy":
            reads.append(attempt_id)
            if len(reads) == 1:
                raise sqlite3.OperationalError("database is locked")
        return read(attempt_id)

    monkeypatch.setattr(controller._transcript_artifacts, "get_recovery_bundle", busy_once)
    assert await controller.resume_pending_jobs(recover_running=True) == 1
    await asyncio.gather(*tuple(controller._running_tasks.values()))
    _assert_recovered(controller, "other")
    assert store.get("busy") == original
    assert database.get_transcript_or_raise("busy")["status"] == "processing"
    assert controller._startup_running_job_ids == {"busy"}
    assert any(call.args[0] > 0 for call in controller._schedule_retry_scan.call_args_list)
    assert await controller.resume_pending_jobs() == 0
    assert reads == ["paid-busy"]

    controller._startup_running_retry_at = controller._loop.time()
    assert await controller.resume_pending_jobs() == 1
    await asyncio.gather(*tuple(controller._running_tasks.values()))
    _assert_recovered(controller, "busy")
    assert not controller._startup_running_job_ids


async def test_delayed_paid_read_cannot_reclaim_a_newer_attempt_of_the_same_result(open_controller, monkeypatch):
    _paid_result(open_controller(), "ready")
    stale, peer = open_controller(), open_controller()
    with monkeypatch.context() as busy:
        busy.setattr(stale._transcript_artifacts, "get_recovery_bundle", Mock(side_effect=sqlite3.OperationalError))
        assert await stale.resume_pending_jobs(recover_running=True) == 0
    assert stale._startup_running_job_ids == {"ready"}

    # The result id stays the same through a different controller's local claim.
    store = peer._job_store
    assert store.queue_provider_result_recovery("ready")
    assert store.mark_running("ready")
    winner = store.get("ready")
    assert winner.attempts == 2 and winner.has_durable_result
    stale._startup_running_retry_at = stale._loop.time()
    assert await stale.resume_pending_jobs() == 0
    assert not stale._startup_running_job_ids
    assert store.get("ready") == winner


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("peer_wins", [False, True])
async def test_local_retry_uses_the_claim_it_read_and_has_no_provider_quota(
    open_controller, monkeypatch, kind, peer_wins
):
    owner, peer = open_controller(), open_controller()
    key = "ready"
    _paid_result(owner, key, kind=kind)
    store = owner._job_store
    assert store.queue_provider_result_recovery(key)
    assert store.mark_running(key)
    assert store.get(key).attempts == 2
    owner._job_max_attempts = 1
    rec = _parent(key, kind=kind, step="Transcribing")
    owner._add_to_history(rec)
    owner._remember_job_id(key, key)
    monkeypatch.setattr(owner, "_retry_delay_seconds", lambda _: 5)
    queue = store.queue_provider_result_recovery
    winner = None

    def transition(*args, **kwargs):
        nonlocal winner
        if peer_wins:
            assert peer._job_store.queue_provider_result_recovery(key)
            assert peer._job_store.mark_running(key)
            winner = peer._job_store.get(key)
        return queue(*args, **kwargs)

    monkeypatch.setattr(store, "queue_provider_result_recovery", transition)
    assert await owner._schedule_retry_if_allowed(rec, TimeoutError("local read timeout"))
    await owner._finish_media_job(rec, workflow=kind, provider="soniox", started_at=owner._loop.time())
    if peer_wins:
        assert store.get(key) == winner
        assert database.get_transcript_or_raise(key)["step"] == "Transcribing"
        assert not owner.has_transcript_record(key)
        owner._broadcast_history_updated.assert_not_awaited()
    else:
        assert store.get(key).status == JobStatus.QUEUED
        assert database.get_transcript_or_raise(key)["step"] == "Retrying local completion in 5s"
        assert rec._media_progress.sample.phase == "retrying"


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("action", ["fail", "succeed", "canceled", "commit", "cancel_at_commit"])
async def test_reclaimed_worker_cannot_finish_or_reschedule_a_newer_paid_attempt(
    open_controller, monkeypatch, kind, action
):
    key = "ready"
    seed = open_controller()
    _paid_result(seed, key, kind=kind)
    store = seed._job_store
    stale = open_controller()
    entered, resume = asyncio.Event(), asyncio.Event()
    peer_entered, peer_resume = asyncio.Event(), asyncio.Event()
    phase = "_commit_transcript_artifact_async" if action.endswith("commit") else "_begin_transcript_artifact_async"
    original = getattr(stale, phase)

    async def hold_stale(*args, **kwargs):
        if action.endswith("commit"):
            assert kwargs["attempt"].id == "paid-ready"
        else:
            assert kwargs["recovery_attempt_id"] == "paid-ready"
        entered.set()
        await resume.wait()
        if action == "fail":
            raise TimeoutError("local read timeout")
        return await original(*args, **kwargs)

    monkeypatch.setattr(stale, phase, hold_stale)
    assert await stale.resume_pending_jobs(recover_running=True) == 1
    stale_task = stale._running_tasks[key]
    try:
        await asyncio.wait_for(entered.wait(), 4)
        assert store.get(key).attempts == 2
        peer = open_controller()
        peer_original = peer._recover_bound_provider_result

        async def hold_peer(*args, **kwargs):
            peer_entered.set()
            await peer_resume.wait()
            return await peer_original(*args, **kwargs)

        monkeypatch.setattr(peer, "_recover_bound_provider_result", hold_peer)
        if action.endswith("commit"):
            # Startup normally defers until lease expiry. Force an earlier
            # requeue to test the commit reservation independently of that delay.
            assert peer._job_store.queue_provider_result_recovery(key)
        assert await peer.resume_pending_jobs(recover_running=True) == 1
        peer_task = peer._running_tasks[key]
        await asyncio.wait_for(peer_entered.wait(), 4)
        running = store.get(key)
        assert running.attempts == 3 and running.status == JobStatus.RUNNING and running.has_durable_result
        if action in {"canceled", "cancel_at_commit"}:
            assert await peer.cancel_transcript(key)
            assert store.get(key).status == JobStatus.CANCELED
            assert database.get_transcript_or_raise(key)["status"] == "stopped"
        before = store.get(key)
        parent = database.get_transcript_or_raise(key)
        assert not parent["content"]
        assert stale._transcript_artifacts.get_head(key) is None
        stale._broadcast_history_updated.reset_mock()
        resume.set()
        await asyncio.wait_for(stale_task, 5)
        assert store.get(key) == before
        assert database.get_transcript_or_raise(key) == parent
        assert stale._transcript_artifacts.get_head(key) is None
        stale._broadcast_history_updated.assert_not_awaited()
        assert not stale.has_transcript_record(key)
    finally:
        resume.set()
        peer_resume.set()
        await asyncio.gather(stale_task, return_exceptions=True)
        if "peer_task" in locals():
            await asyncio.gather(peer_task, return_exceptions=True)
    if action not in {"canceled", "cancel_at_commit"}:
        assert store.get(key).status == JobStatus.COMPLETED
        assert database.get_transcript_or_raise(key)["content"] == "[0:00] Synthetic result."


@pytest.mark.parametrize("kind", ["file", "youtube"])
async def test_terminal_writer_rechecks_attempt_after_a_pending_stop(open_controller, monkeypatch, kind):
    owner, peer = open_controller(), open_controller()
    key = "late-stop"
    _paid_result(owner, key, kind=kind)
    store = owner._job_store
    assert store.queue_provider_result_recovery(key)
    rec = _parent(key, kind=kind, step="Transcribing")
    owner._add_to_history(rec)
    owner._remember_job_id(key, key)
    rec._job_claim = await owner._set_job_running_async(key)
    assert rec._job_claim == (key, 2)
    before = database.get_transcript_or_raise(key)
    save = database.save_transcript_terminal_transition

    def late_save(*args, **kwargs):
        assert peer._job_store.queue_provider_result_recovery(key)
        assert peer._job_store.mark_running(key)
        return save(*args, **kwargs)

    monkeypatch.setattr(database, "save_transcript_terminal_transition", late_save)
    await owner._finalize_canceled_background_job(rec)
    assert store.get(key).status == JobStatus.RUNNING and store.get(key).attempts == 3
    assert database.get_transcript_or_raise(key) == before
    assert not owner.has_transcript_record(key)
    owner._broadcast_history_updated.assert_not_awaited()


async def test_aborted_queue_update_leaves_the_stage_unbound_for_local_retry(open_controller, monkeypatch):
    _seed_result(open_controller(), "ready", "file", False, monkeypatch)
    controller = open_controller()
    store = controller._job_store
    original = store.get("ready")
    # Reject only the queue write. A separate earlier bind would escape the rollback.
    with closing(sqlite3.connect(store._db_path, isolation_level=None)) as connection:
        connection.execute(
            """CREATE TRIGGER reject_queue BEFORE UPDATE ON jobs
               WHEN NEW.status = 'queued' BEGIN SELECT RAISE(ABORT, 'queue unavailable'); END"""
        )
        with pytest.raises(sqlite3.IntegrityError, match="queue unavailable"):
            await controller.resume_pending_jobs(recover_running=True)
        assert store.get("ready") == original
        assert controller._startup_running_retry_at is not None
        connection.execute("DROP TRIGGER reject_queue")

    controller._startup_running_retry_at = controller._loop.time()
    assert await controller.resume_pending_jobs() == 1
    await asyncio.gather(*tuple(controller._running_tasks.values()))
    _assert_recovered(controller, "ready")


async def test_stale_paid_result_lookup_cannot_report_a_completed_peer_as_failed(open_controller, monkeypatch):
    _seed_result(open_controller(), "ready", "file", False, monkeypatch)
    stale, peer = open_controller(), open_controller()
    lookup = stale._startup_provider_result

    async def finish_before_lookup(job):
        assert await peer.resume_pending_jobs(recover_running=True) == 1
        await asyncio.gather(*tuple(peer._running_tasks.values()))
        _assert_recovered(peer, "ready")
        # A completed stage drops out of the scan for unbound results.
        return await lookup(job)

    monkeypatch.setattr(stale, "_startup_provider_result", finish_before_lookup)
    assert await stale.resume_pending_jobs(recover_running=True) == 0
    _assert_recovered(stale, "ready")
    assert all(call.kwargs.get("reason") != "job_failed" for call in stale._broadcast_history_updated.await_args_list)


async def test_paid_result_prelistener_snapshot_excludes_a_newer_local_claim(open_controller, monkeypatch):
    _paid_result(open_controller(), "ready", kind="youtube")
    stale, peer = open_controller(), open_controller()
    assert stale._startup_running_job_ids == peer._startup_running_job_ids == {"ready"}
    recover = peer._recover_bound_provider_result
    started, finish = asyncio.Event(), asyncio.Event()

    async def hold_worker(record, route):
        started.set()
        await finish.wait()
        return await recover(record, route)

    monkeypatch.setattr(peer, "_recover_bound_provider_result", hold_worker)
    assert await peer.resume_pending_jobs(recover_running=True) == 1
    try:
        await asyncio.wait_for(started.wait(), 5)
        winner = peer._job_store.get("ready")
        assert winner.attempts == 2 and winner.status == JobStatus.RUNNING
        # The older controller has not queried the running outcomes yet.
        assert await stale.resume_pending_jobs(recover_running=True) == 0
        assert stale._job_store.get("ready") == winner
    finally:
        finish.set()
        await asyncio.gather(*tuple(peer._running_tasks.values()))
    _assert_recovered(peer, "ready")


@pytest.mark.parametrize("change", ["provider-started", "reclaimed", "refreshed"])
async def test_prelistener_snapshot_resets_only_unchanged_requests(open_controller, monkeypatch, change):
    peer = open_controller()
    store = peer._job_store
    database.save_transcript(_parent("active", step="Transcribing"))
    job = store.enqueue(transcript_id="active", job_id="active", job_type=JobType.FILE)
    assert store.mark_running(job.id)
    assert store.list_running_job_ids() == (job.id,)
    unchanged = store.enqueue(transcript_id="interrupted", job_type=JobType.FILE)
    assert store.mark_running(unchanged.id)
    stale = open_controller()
    # Isolate all three guards, including two updates in the same clock tick.
    timestamp = "2099-01-01T00:00:00" if change == "refreshed" else store.get(job.id).updated_at
    with monkeypatch.context() as clock:
        clock.setattr("src.data.job_store._now_iso", lambda: timestamp)
        if change == "reclaimed":
            assert store.reset_running_to_queued(eligible_job_ids=[job.id]) == 1
            assert store.mark_running(job.id)
        elif change == "provider-started":
            assert store.mark_provider_request_may_be_committed(job.id)
        else:
            assert store.mark_provider_request_safe_to_retry(job.id)
    winner = store.get(job.id)
    with monkeypatch.context() as slots:
        slots.setitem(stale._running_tasks, "occupied", asyncio.current_task())
        assert await stale.resume_pending_jobs(recover_running=True) == 0
    assert store.get(job.id) == winner
    assert store.get(unchanged.id).status == JobStatus.QUEUED
    assert database.get_transcript_or_raise("active")["status"] == "processing"
    assert not stale._startup_running_job_ids


@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("claimed", [False, True], ids=["queued", "claimed"])
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "stage-only"])
async def test_stale_paid_result_scan_leaves_the_peer_revision_intact(
    open_controller, monkeypatch, kind, claimed, bound
):
    _seed_result(open_controller(), "ready", kind, bound, monkeypatch)
    stale, peer = open_controller(), open_controller()
    loop = asyncio.get_running_loop()
    read = stale._job_store.list_running_provider_outcomes
    recover = peer._recover_bound_provider_result
    snapshot, resume_scan = asyncio.Event(), threading.Event()
    started, finish = asyncio.Event(), asyncio.Event()

    def delayed_read(**kwargs):
        jobs = read(**kwargs)
        loop.call_soon_threadsafe(snapshot.set)
        assert resume_scan.wait(5)
        return jobs

    async def hold_worker(record, route):
        started.set()
        await finish.wait()
        return await recover(record, route)

    monkeypatch.setattr(stale._job_store, "list_running_provider_outcomes", delayed_read)
    monkeypatch.setattr(peer, "_recover_bound_provider_result", hold_worker)
    # Keep the older scanner at capacity so normal dispatch cannot hide a lost queue update.
    with monkeypatch.context() as slots:
        slots.setitem(stale._running_tasks, "occupied", asyncio.current_task())
        if not claimed:
            slots.setitem(peer._running_tasks, "occupied", asyncio.current_task())
        scan = asyncio.create_task(stale.resume_pending_jobs(recover_running=True))
        try:
            await asyncio.wait_for(snapshot.wait(), 5)
            assert await peer.resume_pending_jobs(recover_running=True) == int(claimed)
            if claimed:
                await asyncio.wait_for(started.wait(), 5)
            winner = peer._job_store.get("ready")
            assert winner.status == (JobStatus.RUNNING if claimed else JobStatus.QUEUED)
            assert winner.has_durable_result
            resume_scan.set()
            assert await asyncio.wait_for(scan, 5) == 0
            assert peer._job_store.get("ready") == winner
            assert database.get_transcript_or_raise("ready")["status"] == "processing"
        finally:
            resume_scan.set()
            finish.set()
            await asyncio.gather(scan, return_exceptions=True)

    if not claimed:
        assert await peer.resume_pending_jobs() == 1
    await asyncio.gather(*tuple(peer._running_tasks.values()))
    _assert_recovered(peer, "ready")
