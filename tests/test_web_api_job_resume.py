import asyncio
import json
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import database
from src.config import Config
from src.data.job_store import (
    PROVIDER_REQUEST_MAY_BE_COMMITTED,
    PROVIDER_REQUEST_NOT_STARTED,
    JobStatus,
    JobStore,
    JobType,
)
from src.data.transcript_artifact_store import AttemptState, StageUnit
from src.transcript_artifacts import FrozenTranscriptionRoute
from src.web_api import ScriberWebController, TranscriptRecord

pytestmark = pytest.mark.usefixtures("controller_database")

_DURABLE_TRANSCRIPT_TEXT = "Recovered from the durable provider result."


@pytest.fixture
def isolated_recovery_database(monkeypatch, controller_database):
    monkeypatch.setattr(Config, "AUTO_SUMMARIZE", False)
    return controller_database


def _persist_file_projection(
    *,
    transcript_id: str,
    source_path: Path,
    status: str,
    duration: str = "00:05",
    content: str = "stale projection",
) -> TranscriptRecord:
    record = TranscriptRecord(
        id=transcript_id,
        title="Durable recovery",
        date="Today",
        duration=duration,
        status=status,
        type="file",
        language="en",
        step="Failed" if status == "failed" else "Transcribing...",
        source_url=str(source_path),
        content=content,
    )
    database.save_transcript(record)
    return record


def _create_fenced_file_job(
    controller: ScriberWebController,
    store: JobStore,
    *,
    transcript_id: str,
    source_path: Path,
    route: FrozenTranscriptionRoute,
):
    job = store.enqueue(
        transcript_id=transcript_id,
        job_type=JobType.FILE,
        payload={
            "path": str(source_path),
            "title": "Durable recovery",
            "language": "en",
            "executionRoute": controller._job_execution_route(route),
        },
    )
    assert store.mark_running(job.id)
    assert store.mark_provider_request_may_be_committed(job.id)
    return store.get(job.id)


def _persist_provider_result(
    controller: ScriberWebController,
    *,
    transcript_id: str,
    route: FrozenTranscriptionRoute,
    attempt_id: str,
    workload: str = "file",
):
    artifacts = controller._transcript_artifacts
    attempt = artifacts.create_attempt(
        transcript_id=transcript_id,
        workload=workload,
        attempt_id=attempt_id,
    )
    artifacts.persist_route_snapshot(attempt.id, route.snapshot_draft())
    attempt = artifacts.transition_attempt(
        attempt.id,
        expected_state=AttemptState.QUEUED,
        expected_version=attempt.state_version,
        new_state=AttemptState.RESOLVING_SOURCE,
    )
    attempt = artifacts.transition_attempt(
        attempt.id,
        expected_state=AttemptState.RESOLVING_SOURCE,
        expected_version=attempt.state_version,
        new_state=AttemptState.SOURCE_READY,
    )
    attempt = artifacts.transition_attempt(
        attempt.id,
        expected_state=AttemptState.SOURCE_READY,
        expected_version=attempt.state_version,
        new_state=AttemptState.TRANSCRIBING,
    )
    _stage, attempt = artifacts.persist_stage_result(
        attempt.id,
        expected_version=attempt.state_version,
        transcript_text=_DURABLE_TRANSCRIPT_TEXT,
        units=(
            StageUnit(
                source_track="mix",
                start_ms=0,
                end_ms=5000,
                text=_DURABLE_TRANSCRIPT_TEXT,
            ),
        ),
        evidence={"fixtureKind": "durable_recovery"},
    )
    return attempt


def _commit_provider_result(
    controller: ScriberWebController,
    attempt,
    *,
    duration: str = "00:05",
):
    artifacts = controller._transcript_artifacts
    stage = artifacts.get_stage_result(attempt.id)
    assert stage is not None
    attempt = artifacts.transition_attempt(
        attempt.id,
        expected_state=AttemptState.PROVIDER_RESULT_READY,
        expected_version=attempt.state_version,
        new_state=AttemptState.CANONICALIZING,
    )
    attempt = artifacts.transition_attempt(
        attempt.id,
        expected_state=AttemptState.CANONICALIZING,
        expected_version=attempt.state_version,
        new_state=AttemptState.COMMITTING,
    )
    return artifacts.commit_canonical_artifact(
        attempt.id,
        expected_attempt_version=attempt.state_version,
        expected_head_generation=attempt.expected_head_generation,
        segments=stage.units,
        duration=duration,
    )


async def _close_test_controller(controller: ScriberWebController) -> None:
    await controller.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
    controller.shutdown()
    controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_concurrent_retry_scans_are_serialized(monkeypatch, tmp_path):
    store = JobStore(db_path=tmp_path / "jobs.db")
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    state_lock = threading.Lock()
    active = 0
    max_active = 0

    def slow_list_pending(*, limit, excluded_transcript_ids=()):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return []

    monkeypatch.setattr(store, "list_pending", slow_list_pending)
    await asyncio.gather(
        ctl.resume_pending_jobs(limit=10),
        ctl.resume_pending_jobs(limit=10),
    )

    assert max_active == 1


@pytest.mark.asyncio
async def test_runtime_retry_scan_does_not_reset_active_running_jobs(tmp_path):
    loop = asyncio.get_running_loop()
    store = JobStore(db_path=tmp_path / "jobs.db")
    job = store.enqueue(
        transcript_id="tx-active",
        job_type=JobType.FILE,
        payload={"path": str(tmp_path / "active.wav")},
    )
    assert store.mark_running(job.id)
    ctl = ScriberWebController(loop, job_store=store)

    resumed = await ctl.resume_pending_jobs(limit=10, recover_running=False)

    persisted = store.get(job.id)
    assert resumed == 0
    assert persisted is not None
    assert persisted.status == JobStatus.RUNNING


@pytest.mark.asyncio
async def test_startup_scan_can_be_repeated_after_a_database_error(monkeypatch, tmp_path):
    store = JobStore(db_path=tmp_path / "jobs.db")
    jobs = [
        store.enqueue(transcript_id=name, job_type=JobType.FILE, payload={"path": str(tmp_path / f"{name}.wav")})
        for name in ("tx-interrupted", "tx-restarted")
    ]
    assert all(store.mark_running(job.id) for job in jobs)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    ctl._startup_running_job_ids = frozenset(job.id for job in jobs)
    reset = store.reset_running_to_queued
    seen = []

    def flaky_reset(*, eligible_job_ids):
        seen.append(set(eligible_job_ids))
        if len(seen) == 1:
            raise sqlite3.OperationalError("database is locked")
        return reset(eligible_job_ids=eligible_job_ids)

    monkeypatch.setattr(store, "reset_running_to_queued", flaky_reset)
    monkeypatch.setattr(store, "list_pending", lambda **_kwargs: [])
    with pytest.raises(sqlite3.OperationalError):
        await ctl.resume_pending_jobs(recover_running=True)

    # Meanwhile, an ordinary scan started one of the two jobs again.
    running = asyncio.create_task(asyncio.sleep(30))
    ctl._running_tasks["tx-restarted"] = running
    ctl._job_ids_by_transcript["tx-restarted"] = jobs[1].id
    try:
        await ctl.resume_pending_jobs(recover_running=True)
    finally:
        running.cancel()
        ctl._running_tasks.pop("tx-restarted", None)

    assert seen == [{job.id for job in jobs}, {jobs[0].id}]
    assert store.get(jobs[0].id).status == JobStatus.QUEUED
    assert store.get(jobs[1].id).status == JobStatus.RUNNING


@pytest.mark.asyncio
async def test_due_job_backlog_refills_without_exceeding_concurrency(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_JOB_CONCURRENCY", "2")
    store = JobStore(db_path=tmp_path / "jobs.db")
    release_events: dict[str, asyncio.Event] = {}
    run_suffix = f"{tmp_path.parent.name}-{time.time_ns()}"
    for index in range(3):
        file_path = tmp_path / f"queued-{index}.wav"
        file_path.write_bytes(b"RIFF....WAVEfmt ")
        transcript_id = f"tx-backlog-{run_suffix}-{index}"
        release_events[transcript_id] = asyncio.Event()
        store.enqueue(
            transcript_id=transcript_id,
            job_type=JobType.FILE,
            payload={"path": str(file_path), "title": f"Queued {index}"},
        )

    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    started: list[str] = []

    async def _fake_run(rec, _file_path, *, provider):
        started.append(rec.id)
        await release_events[rec.id].wait()
        rec.status = "completed"
        rec.step = "Completed"

    with (
        patch.object(ctl, "_run_file_transcription", new=AsyncMock(side_effect=_fake_run)),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
    ):
        try:
            assert await ctl.resume_pending_jobs(limit=25) == 2
            for _ in range(100):
                if len(started) == 2:
                    break
                await asyncio.sleep(0.01)
            assert len(started) == 2
            assert len([task for task in ctl._running_tasks.values() if not task.done()]) == 2

            release_events[started[0]].set()
            for _ in range(100):
                if len(started) == 3:
                    break
                await asyncio.sleep(0.01)

            assert len(started) == 3
            assert len([task for task in ctl._running_tasks.values() if not task.done()]) <= 2
        finally:
            ctl.begin_shutdown()
            for event in release_events.values():
                event.set()
            await asyncio.gather(*tuple(ctl._running_tasks.values()), return_exceptions=True)


@pytest.mark.asyncio
async def test_resume_pending_youtube_job_restarts_and_completes(isolated_recovery_database):
    loop = asyncio.get_running_loop()
    store = JobStore(db_path=isolated_recovery_database)
    database.save_transcript(
        TranscriptRecord(
            id="tx-resume-youtube",
            title="Resume Video",
            date="Today",
            duration="10:00",
            status="processing",
            type="youtube",
            language="en",
            step="Queued",
            source_url="https://youtube.com/watch?v=resume123",
        )
    )
    store.enqueue(
        transcript_id="tx-resume-youtube",
        job_id="tx-resume-youtube",
        job_type=JobType.YOUTUBE,
        payload={
            "url": "https://youtube.com/watch?v=resume123",
            "title": "Resume Video",
            "channel": "Channel",
            "duration": "10:00",
            "language": "en",
        },
    )

    ctl = ScriberWebController(loop, job_store=store)
    resume_started_at = datetime.now()
    release_run = asyncio.Event()

    async def _fake_run(rec, *, provider):
        await release_run.wait()
        rec.status = "completed"
        rec.step = "Completed"
        await ctl._save_transcript_to_db_async(
            rec,
            require_success=True,
            terminal_parent_transition=True,
        )

    with (
        patch.object(ctl, "_run_youtube_transcription", new=AsyncMock(side_effect=_fake_run)),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
    ):
        resumed = await ctl.resume_pending_jobs(limit=10)
        assert resumed == 1
        task = ctl._running_tasks["tx-resume-youtube"]
        release_run.set()
        await asyncio.gather(task, return_exceptions=True)

    rec = ctl._get_history_record("tx-resume-youtube")
    assert rec is not None
    assert rec.status == "completed"
    assert datetime.fromisoformat(rec.processing_started_at) >= resume_started_at
    job = store.get_by_transcript_id("tx-resume-youtube")
    assert job is not None
    assert job.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_resume_file_job_without_source_marks_failed(isolated_recovery_database):
    loop = asyncio.get_running_loop()
    store = JobStore(db_path=isolated_recovery_database)
    missing_path = isolated_recovery_database.parent / "deleted.wav"
    _persist_file_projection(
        transcript_id="tx-resume-file-missing",
        source_path=missing_path,
        status="processing",
    )
    store.enqueue(
        transcript_id="tx-resume-file-missing",
        job_id="tx-resume-file-missing",
        job_type=JobType.FILE,
        payload={
            "path": str(missing_path),
            "title": "Missing file",
            "language": "de",
        },
    )

    ctl = ScriberWebController(loop, job_store=store)

    with patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()) as broadcast_mock:
        resumed = await ctl.resume_pending_jobs(limit=10)
        assert resumed == 0

    rec = ctl._get_history_record("tx-resume-file-missing")
    assert rec is not None
    assert rec.status == "failed"
    assert rec.content_text() == "stale projection"
    assert "no longer available" in rec.media_error.lower()
    job = store.get_by_transcript_id("tx-resume-file-missing")
    assert job is not None
    assert job.status == JobStatus.FAILED
    broadcast_mock.assert_awaited_once_with(record=rec, reason="job_failed")


@pytest.mark.asyncio
async def test_resume_missing_owned_file_cleans_stale_upload_directory(isolated_recovery_database):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    ctl._downloads_dir = isolated_recovery_database.parent / "downloads"
    upload_dir = ctl._downloads_dir / "files" / "stale-upload"
    upload_dir.mkdir(parents=True)
    missing_path = upload_dir / "missing.wav"
    (upload_dir / "leftover.tmp").write_bytes(b"stale")
    _persist_file_projection(
        transcript_id="tx-resume-owned-file-missing",
        source_path=missing_path,
        status="processing",
    )
    store.enqueue(
        transcript_id="tx-resume-owned-file-missing",
        job_id="tx-resume-owned-file-missing",
        job_type=JobType.FILE,
        payload={"path": str(missing_path), "title": "Missing owned file"},
    )

    with patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()):
        resumed = await ctl.resume_pending_jobs(limit=10)

    assert resumed == 0
    assert not upload_dir.exists()


@pytest.mark.asyncio
async def test_resume_reconciles_terminal_file_job_and_cleans_owned_upload(isolated_recovery_database):
    runtime_dir = isolated_recovery_database.parent
    store = JobStore(db_path=runtime_dir / "jobs.db")
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    ctl._downloads_dir = runtime_dir / "downloads"
    upload_dir = ctl._downloads_dir / "files" / "completed-upload"
    upload_dir.mkdir(parents=True)
    file_path = upload_dir / "sample.wav"
    file_path.write_bytes(b"RIFF....WAVEfmt ")
    job = store.enqueue(
        transcript_id="tx-resume-terminal-file",
        job_id="tx-resume-terminal-file",
        job_type=JobType.FILE,
        payload={"path": str(file_path), "title": "Completed file"},
    )
    rec = TranscriptRecord(
        id=job.transcript_id,
        title="Completed file",
        date="Today",
        duration="00:01",
        status="completed",
        type="file",
        language="auto",
        source_url=str(file_path),
        content="Done",
    )
    ctl._add_to_history(rec)
    database.save_transcript(rec)

    resumed = await ctl.resume_pending_jobs(limit=10)

    assert resumed == 0
    assert not upload_dir.exists()
    persisted_job = store.get(job.id)
    assert persisted_job is not None
    assert persisted_job.status == JobStatus.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "legacy_contract"), [("soniox", False), ("openrouter_stt", True)])
async def test_startup_recovers_exact_durable_result_with_failed_projection_and_missing_source(
    monkeypatch,
    isolated_recovery_database,
    provider,
    legacy_contract,
):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    transcript_id = "tx-durable-missing-source"
    missing_source = isolated_recovery_database.parent / "deleted-source.wav"
    route = ctl._freeze_background_provider_route(
        workload="file",
        provider=provider,
        language="en",
    )
    if provider == "openrouter_stt":
        route = replace(
            route,
            model="microsoft/mai-transcribe-1.5",
            provider_audio_capability_id="openrouter_stt:audio_transcriptions:microsoft/mai-transcribe-1.5",
        )
    if legacy_contract:
        route = replace(route, parser_version="2")
        if provider == "openrouter_stt":
            route = replace(route, response_shape="final_text", timestamp_mode="estimated")
    _persist_file_projection(
        transcript_id=transcript_id,
        source_path=missing_source,
        status="failed",
    )
    job = _create_fenced_file_job(
        ctl,
        store,
        transcript_id=transcript_id,
        source_path=missing_source,
        route=route,
    )
    assert job is not None
    if legacy_contract:
        legacy_payload = dict(job.payload)
        for key in ("responseShape", "timestampMode", "diarizationMode", "parserId", "parserVersion"):
            legacy_payload["executionRoute"].pop(key, None)
        with sqlite3.connect(isolated_recovery_database) as conn:
            conn.execute("UPDATE jobs SET payload = ? WHERE id = ?", (json.dumps(legacy_payload), job.id))
    attempt = _persist_provider_result(
        ctl,
        transcript_id=transcript_id,
        route=route,
        attempt_id="paid-result-missing-source",
    )
    assert store.mark_provider_result_durable(job.id, attempt_id=attempt.id)
    ctl._startup_running_job_ids = frozenset({job.id})
    # The local speaker component and its setting may look different after a
    # restart. That must not hide a transcript that was already paid for.
    installed = not route.local_worker_manifest["componentPresent"]
    monkeypatch.setattr(ctl._speaker_diarizer, "_cached_status", {"installed": installed, "workerVersion": "other"})
    monkeypatch.setattr(Config, "SPEAKER_DIARIZATION_FALLBACK_ENABLED", not Config.SPEAKER_DIARIZATION_FALLBACK_ENABLED)

    prepare_audio = MagicMock(side_effect=AssertionError("durable recovery must not inspect the missing source"))
    try:
        with (
            patch("src.web_api.prepare_provider_audio_file", new=prepare_audio),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
            patch.object(ctl, "_register_task", wraps=ctl._register_task) as registered,
        ):
            resumed = await ctl.resume_pending_jobs(limit=10, recover_running=True)
            assert resumed == 1
            registered.assert_called_once()
            registered_id, task = registered.call_args.args
            assert registered_id == transcript_id
            await task

        persisted = database.get_transcript(transcript_id)
        recovered_job = store.get(job.id)
        assert persisted is not None
        assert persisted["status"] == "completed"
        assert _DURABLE_TRANSCRIPT_TEXT in persisted["content"]
        assert recovered_job is not None
        assert recovered_job.status == JobStatus.COMPLETED
        assert recovered_job.provider_result_attempt_id == attempt.id
        assert ctl._transcript_artifacts.require_attempt(attempt.id).state == AttemptState.COMPLETED
        prepare_audio.assert_not_called()
    finally:
        await _close_test_controller(ctl)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stale_status", "finish_before_scan_returns"), [("processing", True), ("failed", False)])
async def test_startup_reprojects_completed_artifact_instead_of_only_completing_job(
    isolated_recovery_database,
    stale_status,
    finish_before_scan_returns,
):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    transcript_id = f"tx-completed-artifact-{stale_status}"
    missing_source = isolated_recovery_database.parent / f"deleted-{stale_status}.wav"
    route = ctl._freeze_background_provider_route(
        workload="file",
        provider="soniox",
        language="en",
    )
    _persist_file_projection(
        transcript_id=transcript_id,
        source_path=missing_source,
        status="processing",
    )
    job = _create_fenced_file_job(
        ctl,
        store,
        transcript_id=transcript_id,
        source_path=missing_source,
        route=route,
    )
    assert job is not None
    attempt = _persist_provider_result(
        ctl,
        transcript_id=transcript_id,
        route=route,
        attempt_id=f"paid-result-completed-{stale_status}",
    )
    committed = _commit_provider_result(ctl, attempt)
    assert committed.attempt.state == AttemptState.COMPLETED
    assert store.mark_provider_result_durable(job.id, attempt_id=attempt.id)
    ctl._startup_running_job_ids = frozenset({job.id})
    _persist_file_projection(
        transcript_id=transcript_id,
        source_path=missing_source,
        status=stale_status,
        duration="--:--" if stale_status == "processing" else "00:05",
        content="stale projection written after canonical commit",
    )

    prepare_audio = MagicMock(side_effect=AssertionError("completed artifact recovery must remain source-free"))
    schedule_retry_scan = ctl._schedule_next_retry_scan_from_store

    async def finish_recovery_before_retry_scan():
        if finish_before_scan_returns:
            # A recovered task can finish and leave _running_tasks while the
            # startup scan is still awaiting its retry-store queries.
            registered.assert_called_once()
            await registered.call_args.args[1]
            assert transcript_id not in ctl._running_tasks
        await schedule_retry_scan()

    try:
        with (
            patch("src.web_api.prepare_provider_audio_file", new=prepare_audio),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
            patch.object(ctl, "_register_task", wraps=ctl._register_task) as registered,
            patch.object(ctl, "_schedule_next_retry_scan_from_store", new=finish_recovery_before_retry_scan),
        ):
            resumed = await ctl.resume_pending_jobs(limit=10, recover_running=True)
            assert resumed == 1
            registered.assert_called_once()
            registered_id, task = registered.call_args.args
            assert registered_id == transcript_id
            await task

        persisted = database.get_transcript(transcript_id)
        recovered_job = store.get(job.id)
        assert persisted is not None
        assert recovered_job is not None
        if stale_status == "failed":
            # A durable terminal parent is authoritative. Canonical provider
            # evidence may be retried locally, but cannot overwrite that winner.
            assert persisted["status"] == "failed"
            assert "stale projection" in persisted["content"]
            assert recovered_job.status == JobStatus.QUEUED
        else:
            assert persisted["status"] == "completed"
            assert persisted["duration"] == "00:05"
            assert _DURABLE_TRANSCRIPT_TEXT in persisted["content"]
            assert "stale projection" not in persisted["content"]
            assert recovered_job.status == JobStatus.COMPLETED
            assert recovered_job.payload["executedRoute"] == recovered_job.payload["executionRoute"]
        assert recovered_job.provider_result_attempt_id == attempt.id
        prepare_audio.assert_not_called()
    finally:
        await _close_test_controller(ctl)


@pytest.mark.asyncio
async def test_startup_provider_outcome_reconciliation_paginates_beyond_25(
    isolated_recovery_database,
):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    jobs = []
    for index in range(31):
        job = store.enqueue(
            transcript_id=f"tx-unknown-provider-outcome-{index:02d}",
            job_type=JobType.FILE,
            payload={"path": str(isolated_recovery_database.parent / f"{index}.wav")},
        )
        assert store.mark_running(job.id)
        assert store.mark_provider_request_may_be_committed(job.id)
        jobs.append(job)

    async def fail_without_provider_replay(record, message):
        assert "automatic replay was disabled" in message
        job_id = ctl._job_ids_by_transcript[record.id]
        assert store.mark_failed(job_id, last_error=message)

    try:
        with patch.object(
            ctl,
            "_fail_resumed_job",
            new=AsyncMock(side_effect=fail_without_provider_replay),
        ) as fail_mock:
            reconciled = await ctl._reconcile_running_provider_outcomes(
                limit=25,
                eligible_job_ids=frozenset(job.id for job in jobs),
            )

        assert reconciled == 31
        assert fail_mock.await_count == 31
        assert store.list_running_provider_outcomes(limit=100) == []
        assert all(store.get(job.id).status == JobStatus.FAILED for job in jobs)
    finally:
        await _close_test_controller(ctl)


@pytest.mark.asyncio
async def test_startup_recovery_does_not_mutate_job_started_after_running_snapshot(
    isolated_recovery_database,
):
    store = JobStore(db_path=isolated_recovery_database)
    stale_job = store.enqueue(
        transcript_id="tx-stale-at-startup",
        job_type=JobType.FILE,
        payload={
            "path": str(isolated_recovery_database.parent / "stale.wav"),
            "duration": "00:05",
        },
    )
    assert store.mark_running(stale_job.id)

    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    assert ctl._startup_running_job_ids == frozenset({stale_job.id})

    new_job = store.enqueue(
        transcript_id="tx-started-after-snapshot",
        job_type=JobType.FILE,
        payload={
            "path": str(isolated_recovery_database.parent / "new.wav"),
            "duration": "00:05",
        },
    )
    assert store.mark_running(new_job.id)
    assert store.mark_provider_request_may_be_committed(new_job.id)

    try:
        with (
            patch.object(store, "list_pending", return_value=[]),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        ):
            resumed = await ctl.resume_pending_jobs(limit=25, recover_running=True)

        recovered_stale = store.get(stale_job.id)
        untouched_new = store.get(new_job.id)
        assert resumed == 0
        assert recovered_stale is not None
        assert recovered_stale.status == JobStatus.QUEUED
        assert recovered_stale.provider_request_state == PROVIDER_REQUEST_NOT_STARTED
        assert untouched_new is not None
        assert untouched_new.status == JobStatus.RUNNING
        assert untouched_new.provider_request_state == PROVIDER_REQUEST_MAY_BE_COMMITTED
        assert ctl._startup_running_job_ids == frozenset()
    finally:
        await _close_test_controller(ctl)


@pytest.mark.asyncio
async def test_startup_recovers_youtube_durable_result_without_url_or_download(
    isolated_recovery_database,
):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    transcript_id = "tx-youtube-durable-without-url"
    route = ctl._freeze_background_provider_route(
        workload="youtube",
        provider="soniox",
        language="en",
    )
    database.save_transcript(
        TranscriptRecord(
            id=transcript_id,
            title="YouTube durable recovery",
            date="Today",
            duration="--:--",
            status="failed",
            type="youtube",
            language="en",
            step="Failed",
            source_url="",
            content="stale YouTube projection",
        )
    )
    job = store.enqueue(
        transcript_id=transcript_id,
        job_type=JobType.YOUTUBE,
        payload={
            "title": "YouTube durable recovery",
            "duration": "--:--",
            "language": "en",
            "preferCaptions": True,
            "executionRoute": ctl._job_execution_route(route),
        },
    )
    assert store.mark_running(job.id)
    assert store.mark_provider_request_may_be_committed(job.id)
    attempt = _persist_provider_result(
        ctl,
        transcript_id=transcript_id,
        route=route,
        attempt_id="paid-youtube-result-without-url",
        workload="youtube",
    )
    assert store.mark_provider_result_durable(job.id, attempt_id=attempt.id)
    ctl._startup_running_job_ids = frozenset({job.id})

    forbidden_source_io = AssertionError("durable YouTube recovery must not require captions, URL, or audio download")
    download_audio = MagicMock(side_effect=forbidden_source_io)
    download_captions = MagicMock(side_effect=forbidden_source_io)
    prepare_audio = MagicMock(side_effect=forbidden_source_io)
    validate_provider = MagicMock(side_effect=forbidden_source_io)
    try:
        with (
            patch("src.web_api.download_youtube_audio", new=download_audio),
            patch("src.web_api.download_youtube_transcript", new=download_captions),
            patch("src.web_api.prepare_provider_audio_file", new=prepare_audio),
            patch("src.web_api._validate_provider_ready", new=validate_provider),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
            patch.object(ctl, "_register_task", wraps=ctl._register_task) as registered,
        ):
            resumed = await ctl.resume_pending_jobs(limit=10, recover_running=True)
            assert resumed == 1
            registered.assert_called_once()
            registered_id, task = registered.call_args.args
            assert registered_id == transcript_id
            await task

        persisted = database.get_transcript(transcript_id)
        recovered_job = store.get(job.id)
        assert persisted is not None
        assert persisted["status"] == "completed"
        assert persisted["duration"] == "00:05"
        assert _DURABLE_TRANSCRIPT_TEXT in persisted["content"]
        assert recovered_job is not None
        assert recovered_job.status == JobStatus.COMPLETED
        assert recovered_job.provider_result_attempt_id == attempt.id
        assert ctl._transcript_artifacts.require_attempt(attempt.id).state == AttemptState.COMPLETED
        download_audio.assert_not_called()
        download_captions.assert_not_called()
        prepare_audio.assert_not_called()
        validate_provider.assert_not_called()
    finally:
        await _close_test_controller(ctl)


@pytest.mark.asyncio
async def test_startup_repairs_duration_for_completed_youtube_artifact_without_replay(
    isolated_recovery_database,
):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    transcript_id = "tx-youtube-completed-duration-repair"
    route = ctl._freeze_background_provider_route(
        workload="youtube",
        provider="soniox",
        language="en",
    )
    database.save_transcript(
        TranscriptRecord(
            id=transcript_id,
            title="Completed YouTube duration repair",
            date="Today",
            duration="--:--",
            status="processing",
            type="youtube",
            language="en",
            source_url="",
        )
    )
    job = store.enqueue(
        transcript_id=transcript_id,
        job_type=JobType.YOUTUBE,
        payload={
            "title": "Completed YouTube duration repair",
            "duration": "--:--",
            "language": "en",
            "preferCaptions": False,
            "executionRoute": ctl._job_execution_route(route),
        },
    )
    assert store.mark_running(job.id)
    assert store.mark_provider_request_may_be_committed(job.id)
    attempt = _persist_provider_result(
        ctl,
        transcript_id=transcript_id,
        route=route,
        attempt_id="paid-youtube-completed-duration-repair",
        workload="youtube",
    )
    committed = _commit_provider_result(ctl, attempt, duration="--:--")
    assert committed.artifact is not None
    artifact_id = committed.artifact.id
    assert store.mark_provider_result_durable(job.id, attempt_id=attempt.id)
    ctl._startup_running_job_ids = frozenset({job.id})

    with sqlite3.connect(isolated_recovery_database) as conn:
        artifact_count = conn.execute(
            "SELECT COUNT(*) FROM canonical_transcript_artifacts WHERE transcript_id = ?",
            (transcript_id,),
        ).fetchone()[0]

    forbidden_source_io = AssertionError("completed artifact repair must not replay source or provider work")
    try:
        with (
            patch("src.web_api.download_youtube_audio", new=MagicMock(side_effect=forbidden_source_io)),
            patch("src.web_api.download_youtube_transcript", new=MagicMock(side_effect=forbidden_source_io)),
            patch("src.web_api._create_scriber_pipeline", new=MagicMock(side_effect=forbidden_source_io)),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        ):
            assert await ctl.resume_pending_jobs(limit=10, recover_running=True) == 0

        persisted = database.get_transcript(transcript_id)
        recovered_job = store.get(job.id)
        head = ctl._transcript_artifacts.get_head(transcript_id)
        with sqlite3.connect(isolated_recovery_database) as conn:
            repaired_artifact_count = conn.execute(
                "SELECT COUNT(*) FROM canonical_transcript_artifacts WHERE transcript_id = ?",
                (transcript_id,),
            ).fetchone()[0]

        assert persisted is not None
        assert persisted["status"] == "completed"
        assert persisted["duration"] == "00:05"
        assert recovered_job is not None
        assert recovered_job.status == JobStatus.COMPLETED
        assert head is not None
        assert head.artifact_id == artifact_id
        assert repaired_artifact_count == artifact_count == 1
    finally:
        await _close_test_controller(ctl)


@pytest.mark.asyncio
async def test_completed_duration_promotion_observes_cancellation_before_projection(
    monkeypatch,
    isolated_recovery_database,
):
    ctl = ScriberWebController(asyncio.get_running_loop())
    rec = TranscriptRecord(
        id="tx-duration-promotion-cancel",
        title="Duration promotion cancellation",
        date="Today",
        duration="--:--",
        status="completed",
        type="youtube",
        language="en",
    )
    bundle = MagicMock()
    bundle.attempt.id = "attempt-duration-promotion-cancel"
    bundle.stage_result.units = (
        StageUnit(
            source_track="mix",
            start_ms=0,
            end_ms=5000,
            text=_DURABLE_TRANSCRIPT_TEXT,
        ),
    )
    bundle.stage_result.evidence = {"sourceMediaDurationMs": 5000}
    artifact = MagicMock(id="artifact-duration-promotion-cancel")
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()

    def promote(*_args, **_kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=15.0)
        finished.set()
        return True

    monkeypatch.setattr(
        ctl._transcript_artifacts,
        "promote_completed_projection_duration",
        promote,
    )
    task = asyncio.create_task(ctl._promote_completed_artifact_duration(rec, bundle, artifact))
    try:
        # A blocking wait in the same executor can occupy its last free
        # worker. The event establishes ordering, the timeout only bounds hangs.
        await asyncio.wait_for(started.wait(), timeout=10.0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert rec.duration == "--:--"
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        assert rec.duration == "--:--"
    finally:
        release.set()
        if not task.done():
            await asyncio.gather(task, return_exceptions=True)
        await _close_test_controller(ctl)


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate_kind", ["mismatched", "ambiguous"])
async def test_startup_unbound_provider_results_fail_closed(
    isolated_recovery_database,
    candidate_kind,
):
    store = JobStore(db_path=isolated_recovery_database)
    ctl = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    transcript_id = f"tx-unbound-{candidate_kind}"
    missing_source = isolated_recovery_database.parent / f"deleted-{candidate_kind}.wav"
    job_route = ctl._freeze_background_provider_route(
        workload="file",
        provider="soniox",
        language="en",
    )
    _persist_file_projection(
        transcript_id=transcript_id,
        source_path=missing_source,
        status="processing",
    )
    job = _create_fenced_file_job(
        ctl,
        store,
        transcript_id=transcript_id,
        source_path=missing_source,
        route=job_route,
    )
    assert job is not None

    candidate_routes = (
        [
            ctl._freeze_background_provider_route(
                workload="file",
                provider="soniox",
                language="de",
            )
        ]
        if candidate_kind == "mismatched"
        else [job_route, job_route]
    )
    attempt_ids = []
    for index, candidate_route in enumerate(candidate_routes):
        attempt = _persist_provider_result(
            ctl,
            transcript_id=transcript_id,
            route=candidate_route,
            attempt_id=f"unbound-{candidate_kind}-{index}",
        )
        attempt_ids.append(attempt.id)
    ctl._startup_running_job_ids = frozenset({job.id})

    try:
        with (
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
            patch.object(ctl, "_schedule_file_job") as schedule_file,
        ):
            resumed = await ctl.resume_pending_jobs(limit=10, recover_running=True)

        persisted_job = store.get(job.id)
        assert resumed == 0
        assert persisted_job is not None
        assert persisted_job.status == JobStatus.FAILED
        assert persisted_job.provider_result_attempt_id == ""
        failed_projection = database.get_transcript(transcript_id)
        assert failed_projection is not None
        assert "automatic replay was disabled" in failed_projection["mediaError"]
        assert "automatic replay was disabled" not in failed_projection["content"]
        assert all(
            ctl._transcript_artifacts.require_attempt(attempt_id).state == AttemptState.PROVIDER_RESULT_READY
            for attempt_id in attempt_ids
        )
        schedule_file.assert_not_called()
    finally:
        await _close_test_controller(ctl)
