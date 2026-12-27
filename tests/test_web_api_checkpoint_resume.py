from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from src import audio_prepare, database, openrouter_audio, web_api
from src.api.file_transcription_routes import register_file_transcription_routes
from src.api.transcript_routes import TranscriptRecovery, register_transcript_routes
from src.config import Config
from src.core.provider_audio_formats import AudioInputFormat
from src.data.job_store import JobStatus, JobStore, JobType
from src.web_api import ScriberWebController, TranscriptRecord

pytestmark = pytest.mark.usefixtures("controller_database")


@pytest.fixture
def isolated_database(monkeypatch, controller_database):
    monkeypatch.setattr(Config, "AUTO_SUMMARIZE", False)
    return controller_database


async def failed_checkpoint_job(path, *, unknown=False):
    store = JobStore(path)
    controller = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    source = controller._downloads_dir / "files" / "checkpoint-test" / "source.mp3"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"retained original audio")
    rec = TranscriptRecord(
        id="checkpoint-test",
        title="Resume test",
        date="Today",
        duration="00:10",
        status="failed",
        type="file",
        language="en",
        source_url=str(source),
        content="old failure message",
        step="Failed",
    )
    route = controller._freeze_background_provider_route(
        workload="file", provider="openrouter_stt", language="en", model="microsoft/mai-2-transcribe"
    )
    job = store.enqueue(
        transcript_id=rec.id,
        job_type=JobType.FILE,
        payload={"path": str(source), "executionRoute": controller._job_execution_route(route)},
    )
    controller._remember_job_id(rec.id, job.id)
    assert store.mark_running(job.id)
    checkpoint = await controller._file_transcription_checkpoint(rec, source, route)
    await checkpoint.bind(manifest={"parts": [{"index": 1}, {"index": 2}]}, request_shape={"model": route.model})
    await checkpoint.mark_started(1)
    if not unknown:
        await checkpoint.save_success(1, {"text": "paid part"})
    assert store.mark_failed(job.id, last_error="interrupted")
    database.save_transcript(rec)
    return controller, store, job, rec, source, route


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
async def test_delete_waiting_to_publish_intent_cannot_remove_resumed_checkpoint(isolated_database, split):
    path = isolated_database.with_name("jobs.db") if split else isolated_database
    owner, store, job, rec, source, route = await failed_checkpoint_job(path)
    peer = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(path))
    original_save = owner._save_transcript_to_db_async
    started = asyncio.Event()
    release = asyncio.Event()

    async def run_resumed(record, file_path, *, provider):
        checkpoint = await peer._file_transcription_checkpoint(record, file_path, route)
        assert await checkpoint.lookup(1) == {"text": "paid part"}
        started.set()
        await release.wait()

    async def resume_before_delete(record, **kwargs):
        if record.step == "Deleting":
            assert await peer.resume_checkpointed_transcription(rec.id, check_duplicates=True)
            await asyncio.wait_for(started.wait(), 5)
        return await original_save(record, **kwargs)

    peer._run_file_transcription = AsyncMock(side_effect=run_resumed)
    owner._save_transcript_to_db_async = resume_before_delete
    try:
        result, _ = await owner.delete_transcript_record(rec.id)
        assert result == "busy"
        assert store.get(job.id).status == JobStatus.RUNNING
        assert database.get_transcript_or_raise(rec.id)["status"] == "processing"
        assert source.is_file() and store.has_transcription_checkpoint(job.id)
        assert not owner.has_transcript_record(rec.id)
    finally:
        release.set()
        await asyncio.gather(*peer._running_tasks.values())
        await peer._wait_for_detached_tasks()
        peer.close_persistence_stores()
        owner.close_persistence_stores()


@pytest.mark.asyncio
async def test_recovery_reads_only_status_and_checkpoint_evidence(isolated_database):
    controller, store, _, rec, source, _ = await failed_checkpoint_job(isolated_database)
    assert not controller.has_transcript_record(rec.id)
    reads = set()

    def authorize(action, table, column, _db, _trigger):
        if action == sqlite3.SQLITE_READ:
            reads.add((table, column))
        return sqlite3.SQLITE_OK

    try:
        with closing(sqlite3.connect(isolated_database, check_same_thread=False)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.set_authorizer(authorize)
            with (
                patch.object(database, "_get_connection", return_value=conn),
                patch.object(store, "_connect", return_value=conn),
                patch.object(controller, "_transcript_detail_fields", side_effect=AssertionError),
            ):
                assert await controller.transcript_recovery(rec.id) == TranscriptRecovery(
                    rec.id, "file", "failed", True
                )
                source.unlink()
                assert await controller.transcript_recovery(rec.id) == TranscriptRecovery(
                    rec.id, "file", "failed", False
                )
        assert {column for table, column in reads if table == "transcripts"} == {"id", "type", "status", "step"}
        assert {table for table, _ in reads} == {
            "transcripts",
            "jobs",
            "transcription_checkpoints",
            "transcription_parts",
        }
        assert not any(column in {"payload", "manifest", "request_shape"} for _, column in reads)
        assert not controller.has_transcript_record(rec.id)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_recovery_prefers_live_state_and_skips_unrelated_jobs(isolated_database):
    controller, store, _, rec, _, _ = await failed_checkpoint_job(isolated_database)
    try:
        with (
            patch.object(database, "get_transcript_state", side_effect=AssertionError),
            patch.object(database, "get_transcript", side_effect=AssertionError),
        ):
            record = replace(rec, status="stopped", _content_loaded=False, _summary_loaded=False)
            controller._add_to_history(record)
            assert await controller.transcript_recovery(rec.id) == TranscriptRecovery(rec.id, "file", "stopped", True)
            assert not record._content_loaded and not record._summary_loaded
            with patch.object(store, "transcript_resume_available", side_effect=AssertionError):
                for kind, status in (("youtube", "processing"), ("file", "completed"), ("mic", "failed")):
                    controller._add_to_history(replace(record, type=kind, status=status))
                    assert await controller.transcript_recovery(rec.id) == TranscriptRecovery(
                        rec.id, kind, status, False
                    )
                controller._add_to_history(replace(record, step="Deleting"))
                assert await controller.transcript_recovery(rec.id) is None
        # A persisted intent can survive a restart before the deletion finishes.
        controller._remove_from_history(rec.id)
        database.save_transcript(replace(rec, step="Deleting"))
        assert await controller.transcript_recovery(rec.id) is None
    finally:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,action", [("metadata", "delete"), ("eligibility", "resume")])
async def test_recovery_rechecks_live_state_after_concurrent_changes(isolated_database, monkeypatch, stage, action):
    controller, store, _, rec, _, _ = await failed_checkpoint_job(isolated_database)
    owner, method = (
        (database, "get_transcript_state") if stage == "metadata" else (store, "transcript_resume_available")
    )
    read = getattr(owner, method)
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked(transcript_id):
        result = read(transcript_id)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return result

    monkeypatch.setattr(owner, method, blocked)
    task = asyncio.create_task(controller.transcript_recovery(rec.id))
    try:
        await asyncio.wait_for(started.wait(), 5)
        if action == "delete":
            assert (await controller.delete_transcript_record(rec.id))[0] == "deleted"
            expected = None
        else:
            controller._add_to_history(replace(rec, status="processing", step="Queued (resumed)"))
            expected = TranscriptRecovery(rec.id, "file", "processing", False)
        release.set()
        assert await task == expected
        assert await controller.transcript_recovery(rec.id) == expected
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        store.close()


@pytest.mark.asyncio
async def test_explicit_resume_reuses_identity_and_rejects_double_queue(isolated_database):
    controller, store, job, rec, source, route = await failed_checkpoint_job(isolated_database)
    with (
        patch.object(controller, "_schedule_retry_scan"),
        patch.object(controller, "_load_or_freeze_background_route", new=AsyncMock(return_value=route)),
        patch.object(controller, "resume_pending_jobs", new=AsyncMock(return_value=0)),
        patch.object(controller, "_broadcast_history_updated", new=AsyncMock()),
    ):
        detail = await controller.get_transcript(rec.id)
        assert detail["resumeAvailable"] is True
        assert await controller.resume_checkpointed_transcription(rec.id)
        assert not await controller.resume_checkpointed_transcription(rec.id)
    resumed_job = store.get(job.id)
    assert resumed_job.status == JobStatus.QUEUED
    assert resumed_job.payload["checkpointResumeRequested"] is True
    assert database.get_transcript(rec.id)["status"] == "processing"
    assert database.get_transcript(rec.id)["content"] == ""
    assert source.read_bytes() == b"retained original audio"
    store.close()


@pytest.mark.asyncio
async def test_resume_notice_requires_an_existing_file_and_the_latest_job(isolated_database):
    controller, store, job, rec, source, _ = await failed_checkpoint_job(isolated_database)
    try:
        assert store.transcript_resume_available(rec.id)
        source.unlink()
        assert not store.transcript_resume_available(rec.id)
        source.write_bytes(b"retained original audio")
        # A tie in creation time has the same ID ordering as get_by_transcript_id.
        with patch("src.data.job_store._now_iso", return_value=job.created_at):
            newer = store.enqueue(transcript_id=rec.id, job_type=JobType.FILE, job_id=job.id + "-new")
        assert store.get_by_transcript_id(rec.id).id == newer.id
        assert store.checkpoint_resume_available(job.id)
        assert not (await controller.get_transcript(rec.id))["resumeAvailable"]
    finally:
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_unknown_request_cannot_resume_from_public_controller(isolated_database):
    controller, store, _, rec, _, _ = await failed_checkpoint_job(isolated_database, unknown=True)
    detail = await controller.get_transcript(rec.id)
    assert detail["resumeAvailable"] is False
    with pytest.raises(ValueError, match="unresolved"):
        await controller.resume_checkpointed_transcription(rec.id)
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_status", ["failed", "stopped"])
async def test_restart_adopts_explicit_queue_even_if_parent_save_was_interrupted(isolated_database, old_status):
    controller, store, job, rec, source, route = await failed_checkpoint_job(isolated_database)
    from src.data.transcription_part_store import source_sha256

    if old_status == "stopped":
        database.save_transcript(replace(rec, status="stopped", step="Stopped by user"))
    assert store.queue_checkpoint_resume(job.id, source_digest=source_sha256(source), expected_attempt=1)
    assert database.get_transcript(rec.id)["status"] == old_status
    schedule = Mock(return_value=True)
    with (
        patch.object(controller, "_schedule_file_job", schedule),
        patch.object(controller, "_schedule_retry_scan"),
        patch.object(controller, "_broadcast_history_updated", new=AsyncMock()),
    ):
        assert await controller.resume_pending_jobs() == 1
    resumed = schedule.call_args.args[0]
    assert resumed.id == rec.id
    assert resumed.status == "processing"
    assert resumed.content == ""
    assert database.get_transcript(rec.id)["status"] == "processing"
    assert store.has_transcription_checkpoint(job.id)
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("old_status", ["failed", "stopped"])
async def test_stopping_resumed_work_blocks_replay_even_when_the_job_write_fails(
    isolated_database, monkeypatch, claimed, old_status
):
    controller, store, job, rec, source, route = await failed_checkpoint_job(isolated_database)
    if old_status == "stopped":
        database.save_transcript(replace(rec, status="stopped", step="Stopped by user"))
    monkeypatch.setattr(ScriberWebController, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(ScriberWebController, "_broadcast_history_updated", AsyncMock())
    try:
        with (
            patch.object(controller, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
            # Let the dispatcher reload and cache the admitted parent. Pause
            # just before runner registration so both claim states are testable.
            patch.object(controller, "_schedule_file_job") as schedule,
        ):
            assert await controller.resume_checkpointed_transcription(rec.id)
            schedule.assert_called_once()
            assert controller._get_history_record(rec.id) is schedule.call_args.args[0]
        if claimed:
            assert store.mark_running(job.id)
            controller._register_task(rec.id, asyncio.create_task(asyncio.Event().wait()))
        with patch.object(store, "mark_terminal_projection_pending", side_effect=OSError("write failed")):
            assert await controller.cancel_transcript(rec.id)
        assert database.get_transcript(rec.id)["status"] == "stopped"
        assert store.get(job.id).status == (JobStatus.RUNNING if claimed else JobStatus.QUEUED)
    finally:
        controller.close_persistence_stores()

    restarted = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(isolated_database))
    try:
        with patch.object(restarted, "_schedule_file_job") as schedule:
            assert await restarted.resume_pending_jobs(recover_running=True) == 0
            assert await restarted.resume_pending_jobs() == 0
            schedule.assert_not_called()
        assert restarted._job_store.get(job.id).status == JobStatus.CANCELED
        assert restarted._job_store.has_transcription_checkpoint(job.id)
        assert source.is_file()
        assert (await restarted.transcript_recovery(rec.id)).resume_available
    finally:
        restarted.close_persistence_stores()


@pytest.mark.asyncio
async def test_older_resume_must_never_override_a_newer_terminal_parent(isolated_database):
    controller, store, job, rec, source, _ = await failed_checkpoint_job(isolated_database)
    from src.data.transcription_part_store import source_sha256

    try:
        assert store.queue_checkpoint_resume(job.id, source_digest=source_sha256(source), expected_attempt=1)
        # A second failure can have the same status, but it belongs to a later revision.
        database.save_transcript(replace(rec, updated_at="2031-02-11T12:30:45", content="new failure"))
        with (
            patch.object(controller, "_schedule_file_job") as schedule,
            patch.object(controller, "_schedule_retry_scan"),
            patch.object(controller, "_broadcast_history_updated", new=AsyncMock()),
        ):
            assert await controller.resume_pending_jobs() == 0
            schedule.assert_not_called()
        assert store.get(job.id).status == JobStatus.FAILED
        assert database.get_transcript(rec.id)["content"] == "new failure"
    finally:
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_terminal_settlement_retains_source_until_explicit_delete(isolated_database):
    controller, store, job, rec, source, _ = await failed_checkpoint_job(isolated_database)
    controller._add_to_history(rec)
    await controller._settle_terminal_background_job(rec, cleanup_reason="failed")
    assert source.exists()
    assert store.get(job.id).terminal_projection_pending is False
    status, _ = await controller.delete_transcript_record(rec.id)
    assert status == "deleted"
    assert not source.exists()
    assert not store.has_transcription_checkpoint(job.id)
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["lookup", "projection", "deleted"])
async def test_unavailable_checkpoint_parent_never_blocks_other_ready_work(isolated_database, monkeypatch, failure):
    from src.data.transcription_part_store import source_sha256

    controller, store, job, rec, source, _ = await failed_checkpoint_job(isolated_database)
    monkeypatch.setattr(controller, "_schedule_retry_scan", Mock())
    monkeypatch.setattr(controller, "_broadcast_history_updated", AsyncMock())
    schedule = Mock(return_value=True)
    monkeypatch.setattr(controller, "_schedule_file_job", schedule)
    try:
        assert store.queue_checkpoint_resume(job.id, source_digest=source_sha256(source), expected_attempt=1)
        next_parent = replace(rec, id="independent", status="processing", step="Queued")
        database.save_transcript(next_parent)
        store.enqueue(transcript_id=next_parent.id, job_type=JobType.FILE, payload={"path": str(source)})
        if failure == "deleted":
            assert database.delete_transcript(rec.id)
        elif failure == "projection":
            monkeypatch.setattr(database, "reopen_checkpoint_parent", Mock(side_effect=sqlite3.OperationalError()))
        else:
            read = database.get_transcript
            monkeypatch.setattr(database, "get_transcript", lambda key: None if key == rec.id else read(key))
        assert await controller.resume_pending_jobs() == 1
        assert [args[0].id for args, _ in schedule.call_args_list] == [next_parent.id]
        assert job.id not in {item.id for item in store.list_pending()}
        assert store.has_transcription_checkpoint(job.id)
        assert source.is_file()
    finally:
        controller.close_persistence_stores()


@pytest.mark.asyncio
@pytest.mark.parametrize("old_status", ["failed", "stopped"])
async def test_stop_revokes_a_queued_resume_even_when_terminal_status_writes_fail(isolated_database, old_status):
    controller, store, job, rec, source, route = await failed_checkpoint_job(isolated_database)
    database.save_transcript(replace(rec, status=old_status))
    controller._add_to_history(rec)
    try:
        with store._connect() as conn:
            conn.execute(
                """CREATE TRIGGER delayed_projection BEFORE UPDATE OF status ON transcripts
                   WHEN NEW.status='processing' BEGIN SELECT RAISE(FAIL,'projection unavailable'); END"""
            )
            conn.execute(
                """CREATE TRIGGER failed_stop BEFORE UPDATE OF status ON jobs
                   WHEN OLD.status='queued' AND NEW.status IN ('failed','canceled')
                   BEGIN SELECT RAISE(FAIL,'queue status unavailable'); END"""
            )
        with (
            patch.object(controller, "_schedule_retry_scan"),
            patch.object(controller, "_broadcast_history_updated", AsyncMock()),
            patch.object(controller, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
            patch.object(controller, "resume_pending_jobs", AsyncMock(return_value=0)),
        ):
            assert await controller.resume_checkpointed_transcription(rec.id)
            assert await controller.cancel_transcript(rec.id)
        with store._connect() as conn:
            conn.execute("DROP TRIGGER delayed_projection")
            conn.execute("DROP TRIGGER failed_stop")
        persisted = database.get_transcript(rec.id)
        assert not store.get(job.id).resumes_parent(persisted["status"], persisted["updatedAt"])
        assert source.is_file()
    finally:
        controller.close_persistence_stores()

    restarted = ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(isolated_database))
    try:
        with patch.object(restarted, "_schedule_file_job") as schedule, patch.object(restarted, "_schedule_retry_scan"):
            assert await restarted.resume_pending_jobs(recover_running=True) == 0
        schedule.assert_not_called()
        assert restarted._job_store.has_transcription_checkpoint(job.id)
    finally:
        restarted.close_persistence_stores()


@pytest.mark.asyncio
async def test_peer_consuming_projection_before_response_is_still_one_accepted_request(isolated_database):
    controller, store, job, rec, _, route = await failed_checkpoint_job(isolated_database)
    controller._add_to_history(rec)
    real = store.project_checkpoint_resume

    def peer_first(*args, **kwargs):
        assert real(*args, **kwargs)
        assert store.mark_running(job.id)
        return real(*args, **kwargs)

    try:
        with (
            patch.object(store, "project_checkpoint_resume", side_effect=peer_first),
            patch.object(controller, "_schedule_retry_scan"),
            patch.object(controller, "_broadcast_history_updated", AsyncMock()),
            patch.object(controller, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
            patch.object(controller, "_schedule_file_job") as schedule,
        ):
            assert await controller.resume_checkpointed_transcription(rec.id)
            assert (await controller.get_transcript(rec.id))["status"] == "processing"
        schedule.assert_not_called()
        assert store.get(job.id).attempts == 2
    finally:
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_checkpoint_projection_is_consumed_even_with_equal_timestamps(isolated_database):
    controller, store, job, rec, source, route = await failed_checkpoint_job(isolated_database)
    original = replace(rec, status="stopped", step="Stopped by user")
    database.save_transcript(original)
    try:
        with (
            patch.object(controller, "_schedule_retry_scan"),
            patch.object(controller, "_load_or_freeze_background_route", AsyncMock(return_value=route)),
            patch.object(controller, "resume_pending_jobs", AsyncMock(return_value=0)),
            patch.object(controller, "_broadcast_history_updated", AsyncMock()),
        ):
            assert await controller.resume_checkpointed_transcription(rec.id)
        assert "checkpointResumeFrom" not in store.get(job.id).payload
        # A concurrent controller has confirmed a stop at the very same timestamp.
        database.save_transcript(original)
        with (
            patch.object(controller, "_schedule_retry_scan"),
            patch.object(controller, "_schedule_file_job") as schedule,
        ):
            assert await controller.resume_pending_jobs() == 0
            schedule.assert_not_called()
        assert store.get(job.id).status == JobStatus.CANCELED
        assert source.is_file()
    finally:
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_legacy_and_explicit_response_contracts_survive_model_upgrade(isolated_database):
    controller, store, _, rec, _, route = await failed_checkpoint_job(isolated_database)
    old = controller._restore_response_contract(route, {})
    assert old.response_shape == "final_text"
    assert old.timestamp_mode == "estimated"
    assert old.parser_version == "2"
    explicit = controller._job_execution_route(replace(route, parser_version="old-parser", timestamp_mode="estimated"))
    restored = controller._restore_response_contract(route, explicit)
    assert restored.parser_version == "old-parser"
    assert restored.timestamp_mode == "estimated"
    store.close()


@pytest.mark.asyncio
async def test_delete_completes_locally_while_cloud_cleanup_retries_durably(isolated_database, monkeypatch):
    controller, store, job, rec, source, _ = await failed_checkpoint_job(isolated_database)
    with sqlite3.connect(isolated_database) as conn:
        conn.executemany(
            "INSERT INTO soniox_resource_cleanup(job_id,region,resource_kind,resource_id) VALUES(?,?,?,?)",
            [(job.id, "eu", kind, f"known-{kind}") for kind in ("file", "transcription")],
        )
    state = {"status": 503}
    requests = []

    @asynccontextmanager
    async def delete(url, **kwargs):
        requests.append(url)
        yield SimpleNamespace(status=state["status"])

    controller._provider_http_transport = SimpleNamespace(
        session_view=AsyncMock(return_value=SimpleNamespace(delete=delete))
    )
    monkeypatch.setattr(Config, "get_api_key", lambda _provider: "test-key")
    controller._add_to_history(rec)
    with patch.object(controller, "_schedule_retry_scan") as retry:
        status, _ = await controller.delete_transcript_record(rec.id)
        await controller._wait_for_detached_tasks()
        assert status == "deleted"
        assert not source.exists()
        assert len(store.list_soniox_cleanup()) == 2
        retry.assert_called_with(60.0)
        assert len(requests) == 1
        assert requests[0].endswith("/transcriptions/known-transcription")
        state["status"] = 204
        assert await controller.resume_pending_jobs() == 0
        await controller._wait_for_detached_tasks()
    assert store.list_soniox_cleanup() == []
    assert requests[-1].endswith("/files/known-file")
    store.close()


@pytest.mark.asyncio
async def test_youtube_first_audio_refinement_preserves_frozen_response_contract(isolated_database, monkeypatch):
    store = JobStore(isolated_database)
    controller = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    rec = TranscriptRecord(
        id="youtube-legacy",
        title="Legacy response",
        date="Today",
        duration="00:10",
        status="processing",
        type="youtube",
        language="en",
        source_url="https://youtube.com/watch?v=unused",
        _youtube_prefer_captions=False,
    )
    route = replace(
        controller._freeze_background_provider_route(
            workload="youtube", provider="openrouter_stt", language="en", model="microsoft/mai-transcribe-2"
        ),
        parser_version="2",
        response_shape="final_text",
        timestamp_mode="estimated",
    )
    monkeypatch.setattr(controller, "_ensure_artifact_transcript_row", AsyncMock())
    monkeypatch.setattr(controller, "_recover_bound_provider_result", AsyncMock(return_value=None))
    monkeypatch.setattr("src.web_api._validate_provider_ready", lambda _: None)
    stop = AsyncMock(side_effect=RuntimeError("stop-before-provider"))
    monkeypatch.setattr(controller, "_begin_transcript_artifact_async", stop)
    with pytest.raises(RuntimeError, match="stop-before-provider"):
        await controller._run_youtube_transcription(rec, provider="openrouter_stt", frozen_route=route)
    refined = stop.call_args.args[1]
    assert (refined.parser_version, refined.response_shape, refined.timestamp_mode) == (
        route.parser_version,
        route.response_shape,
        route.timestamp_mode,
    )
    store.close()


@pytest.fixture
def youtube_audio(monkeypatch):
    """Keep the real preparation, split, checkpoint and merge code. Replace only the media tools."""
    duration_ms = 7_260_000  # One minute longer than the two-hour request limit.
    durations = {}

    async def download(_url, *, output_dir, on_progress):
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "audio.webm"
        path.write_bytes(b"fixture-original-opus")
        return path

    def probe(path):
        fmt = AudioInputFormat.WEBM_OPUS if path.suffix == ".webm" else AudioInputFormat.MP3
        return audio_prepare.ProbedAudioInput(
            fmt, fmt.container.value, fmt.codec.value, 16000, 1, durations.get(path, duration_ms), path.stat().st_size
        )

    async def convert(_command, target):
        target.write_bytes(b"fixture-prepared-mp3")

    async def split(command, target):
        start = float(command[command.index("-ss") + 1]) if "-ss" in command else 0
        durations[target] = round(float(command[command.index("-t") + 1]) * 1000)
        target.write_bytes(b"first" if start == 0 else b"second")

    async def cut(_ffmpeg, _source, candidate, _minimum, _maximum):
        return candidate

    for module in (audio_prepare, openrouter_audio):
        monkeypatch.setattr(module, "probe_audio_input_file", probe)
        monkeypatch.setattr(module, "require_media_tool", lambda _name: "fixture-ffmpeg")
    monkeypatch.setattr(audio_prepare, "_run_generated_preparation", convert)
    monkeypatch.setattr(openrouter_audio, "_run_part_command", split)
    monkeypatch.setattr(openrouter_audio, "_silence_cut", cut)
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda _source: duration_ms / 1000)
    captions = AsyncMock(return_value=None)
    audio = AsyncMock(side_effect=download)
    monkeypatch.setattr(web_api, "download_youtube_transcript", captions)
    monkeypatch.setattr(web_api, "download_youtube_audio", audio)
    return captions, audio


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prefer_captions,lost_response",
    [(True, False), (True, True)],
    ids=["fallback-429", "unknown-outcome"],
)
async def test_youtube_resume_api_reuses_only_confirmed_parts(
    isolated_database, monkeypatch, youtube_audio, prefer_captions, lost_response
):
    captions, audio = youtube_audio
    uploads = []

    async def session_view(*, provider, marker):
        assert provider == "openrouter_stt"

        @asynccontextmanager
        async def post(_url, *, data, **_kwargs):
            marker("first_request_chunk_sent")
            uploads.append(base64.b64decode(json.load(data)["input_audio"]["data"]))
            if len(uploads) == 2 and lost_response:
                raise TimeoutError
            status = 429 if len(uploads) == 2 else 200
            payload = {"error": {"code": 429}} if status == 429 else {"text": uploads[-1].decode()}
            yield SimpleNamespace(
                status=status,
                headers={"Retry-After": "3600"},
                text=AsyncMock(return_value=json.dumps(payload)),
            )

        return SimpleNamespace(post=post)

    monkeypatch.setattr(Config, "YOUTUBE_PREFER_CAPTIONS", True)
    monkeypatch.setattr(Config, "SPEAKER_DIARIZATION_FALLBACK_ENABLED", False)
    monkeypatch.setattr(Config, "DEFAULT_OPENROUTER_STT_MODEL", "microsoft/mai-transcribe-2.5")
    monkeypatch.setattr(Config, "get_api_key", lambda _provider: "fixture-key")
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _provider: None)
    store = JobStore(isolated_database)

    def new_controller():
        controller = ScriberWebController(asyncio.get_running_loop(), job_store=store)
        controller._provider_http_transport = SimpleNamespace(session_view=session_view)
        monkeypatch.setattr(controller, "_provider_candidates", lambda: ["openrouter_stt"])
        monkeypatch.setattr(controller, "_schedule_retry_scan", Mock())
        return controller

    async def call(method, path):
        request = make_mocked_request(method, path, match_info={"id": rec.id}, app=app)
        route = await app.router.resolve(request)
        return await route.handler(request)

    controller = new_controller()
    try:
        rec = await controller.start_youtube_transcription(
            {"url": "https://www.youtube.com/watch?v=abc123deFGH", "preferCaptions": prefer_captions}
        )
        await asyncio.gather(*controller._running_tasks.values())
        job = store.get_by_transcript_id(rec.id)
        assert uploads == [b"first", b"second"]
        assert job.status == JobStatus.FAILED
        source = store.checkpoint_source_path(job.id)
        assert source.read_bytes() == b"fixture-original-opus"
        assert list(source.parent.iterdir()) == [source]

        # Also exercise a restart without in-memory route or caption preferences.
        await controller._wait_for_detached_tasks()
        store.close()
        controller = new_controller()
        app = web.Application()
        register_transcript_routes(app, controller=controller, renderer=Mock())
        register_file_transcription_routes(app, controller=controller)
        assert await controller.resume_pending_jobs() == 0
        path = f"/api/transcripts/{rec.id}"
        detail = await call("GET", path)
        assert detail.status == 200
        full = json.loads(detail.text)
        assert full["resumeAvailable"] is (not lost_response)
        recovery = await call("GET", path + "?view=recovery")
        assert recovery.status == 200
        assert json.loads(recovery.text) == {key: full[key] for key in ("id", "type", "status", "resumeAvailable")}
        response = await call("POST", f"{path}/resume-file")
        await asyncio.gather(*controller._running_tasks.values())
        final = store.get_by_transcript_id(rec.id)
        assert final.id == job.id
        audio.assert_awaited_once()
        assert captions.await_count == int(prefer_captions)
        if lost_response:
            assert response.status == 409
            assert final.status == JobStatus.FAILED
            assert final.attempts == 1
            assert uploads == [b"first", b"second"]
            return
        assert response.status == 202
        assert json.loads(response.text) == {"success": True, "id": rec.id}
        assert final.attempts == 2
        assert final.status == JobStatus.COMPLETED
        assert final.payload["executedRoute"] == job.payload["executionRoute"]
        assert uploads == [b"first", b"second", b"second"]
        completed = json.loads((await call("GET", path)).text)
        assert completed["resumeAvailable"] is False
        assert [word for word in completed["content"].split() if not word.startswith("[")] == ["first", "second"]
        assert not source.exists()
    finally:
        await controller._wait_for_detached_tasks()
        store.close()
