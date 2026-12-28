"""Transient media progress using a real isolated store and synthetic workers."""

import asyncio
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

from src import database, file_transcription_parts, openrouter_audio, web_api
from src.config import Config
from src.core.media_progress import MediaProgress, MediaProgressSample, estimate_transcription_seconds
from src.core.ws_contracts import WSContractError, transcript_progress_event, validate_event_payload
from src.data.job_store import JobType
from src.data.transcript_artifact_store import TranscriptArtifactStore
from src.data.transcription_part_store import TranscriptionPartOutcomeUnknown
from src.transcript_artifacts import freeze_provider_route
from src.web_api import ScriberWebController, TranscriptRecord
from src.youtube_download import DownloadProgress, YouTubeDownloadError


@pytest_asyncio.fixture
async def controller(monkeypatch, tmp_path):
    database._close_all_connections()
    path = tmp_path / "transcripts.db"
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DATABASE_PATH", str(path))
    monkeypatch.setenv("SCRIBER_DOWNLOADS_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("SCRIBER_SKIP_LEGACY_DATA_MIGRATION", "1")
    monkeypatch.setattr(database, "_DB_PATH", path)
    monkeypatch.setattr(Config, "AUTO_SUMMARIZE", False)
    monkeypatch.setattr(Config, "SPEAKER_DIARIZATION_FALLBACK_ENABLED", False)
    ctl = ScriberWebController(asyncio.get_running_loop())
    try:
        yield ctl
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        ctl.shutdown()
        ctl.close_persistence_stores()


def record(transcript_id="file-1", kind="file"):
    return TranscriptRecord(
        id=transcript_id,
        title="Private recording",
        date="Today",
        duration="01:40",
        type=kind,
        status="processing",
        language="de",
        source_url="https://youtube.com/watch?v=private" if kind == "youtube" else "C:/private/path",
        _youtube_prefer_captions=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "failure", "hint"),
    [
        ("file", TimeoutError("private response?token=secret"), "timed out"),
        ("file", TranscriptionPartOutcomeUnknown(), "request outcome is unknown"),
        ("youtube", YouTubeDownloadError("Private video at https://private.url/?token=secret"), "private video"),
        ("youtube", YouTubeDownloadError("Sign in to confirm your age: token=secret"), "sign-in"),
        ("youtube", YouTubeDownloadError("socket.gaierror: getaddrinfo failed token=secret"), "connect"),
        ("youtube", RuntimeError("private response?token=secret"), ""),
    ],
)
async def test_media_failure_keeps_speech_and_separates_recovery_hints(controller, monkeypatch, kind, failure, hint):
    rec = record("failed-media", kind)
    database.save_transcript(rec)
    rec.append_final_text("[Error] is a word from the recording.")
    rec.append_final_text("These are the last words.")
    expected = "[Error] is a word from the recording.\n\nThese are the last words."
    monkeypatch.setattr(controller, "_schedule_retry_if_allowed", AsyncMock(return_value=False))
    await controller._fail_media_transcription(
        rec,
        failure,
        workflow=kind,
        provider="soniox",
        provider_phase=False,
        provider_result_received=False,
    )
    assert rec.content_text() == expected
    assert database.save_transcript_terminal_transition(rec)
    detail = await controller.get_transcript(rec.id)
    history = await controller.list_transcripts()
    assert detail["content"] == expected
    assert detail["mediaError"] and hint in detail["mediaError"].lower()
    assert "secret" not in repr(detail)
    assert "secret" not in repr(history)
    assert history["items"][0]["mediaError"] == detail["mediaError"]
    assert history["items"][0]["preview"] == " ".join(expected.split())
    assert database.search_transcript_metadata("secret")["total"] == 0
    restored = controller._record_from_persisted_data(detail)
    assert restored.media_error == detail["mediaError"]
    restored.reset_transcription_attempt()
    assert not restored.media_error


def test_snapshot_clock_is_stable_until_a_new_measurement(monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr("src.core.media_progress.time", SimpleNamespace(monotonic=clock))
    state = MediaProgress(estimated_finish=115)
    first = state.update("transcribing", unit="parts", completed=0, total=3)
    assert first.estimated_remaining_seconds == 15
    assert datetime.fromisoformat(first.phase_started_at).tzinfo is UTC
    clock.return_value = 104
    assert state.update("transcribing", unit="parts", completed=0, total=3) is None
    assert state.sample is first
    second = state.update("transcribing", unit="parts", completed=1, total=3, eta_seconds=8)
    assert second.phase_started_at == first.phase_started_at
    assert second.estimated_remaining_seconds == 11
    assert second.eta_seconds == 8
    clock.return_value = 118
    third = state.update("transcribing", unit="parts", completed=2, total=3)
    assert "estimatedRemainingSeconds" not in third.public()
    assert "etaSeconds" not in third.public()
    finalizing = state.update("finalizing")
    assert finalizing.phase_started_at == finalizing.sampled_at
    assert set(finalizing.public()) == {"phase", "phaseStartedAt", "sampledAt"}


def test_part_eta_supersedes_conflicting_historical_deadline(monkeypatch):
    monkeypatch.setattr("src.core.media_progress.time", SimpleNamespace(monotonic=lambda: 118))
    state = MediaProgress(estimated_finish=125)
    sample = state.update("transcribing", unit="parts", completed=1, total=3, eta_seconds=10)
    assert sample.eta_seconds == 10
    assert sample.estimated_remaining_seconds is None and state.estimated_finish is None


def test_estimation_requires_similar_durations_and_a_consistent_majority():
    assert estimate_transcription_seconds(100, [(100, 10), (100, 11)]) is None
    assert estimate_transcription_seconds(100, [(10, 1), (100, 10), (100, 11)]) is None
    assert estimate_transcription_seconds(100, [(100, 2), (100, 10), (100, 90)]) is None
    assert estimate_transcription_seconds(100, [(100, 10), (100, 10), (100, 100)]) is None
    assert estimate_transcription_seconds(100, [(90, 9), (100, 11), (120, 12), (100, 900)]) == 10


@pytest.mark.asyncio
async def test_local_estimate_uses_only_recent_matching_successful_first_file_attempts(controller):
    store = controller._transcript_artifacts
    route = freeze_provider_route(workload="file", provider="soniox", language="de")

    def seed(key, elapsed, *, selected=route, state="completed", retry=False, age=1):
        rec = record(key, selected.workload)
        rec.status = "completed"
        database.save_transcript(rec)
        if retry:
            store.create_attempt(transcript_id=key, workload=selected.workload)
        attempt = store.create_attempt(transcript_id=key, workload=selected.workload)
        store.persist_route_snapshot(attempt.id, selected.snapshot_draft())
        finished = datetime.now(UTC) - timedelta(days=age)
        started = finished - timedelta(seconds=elapsed)
        with store._connect() as conn:
            conn.execute(
                "UPDATE transcription_attempts SET state = ?, created_at = ?, finished_at = ? WHERE id = ?",
                (state, started.isoformat(), finished.isoformat(), attempt.id),
            )

    seed("one", 9)
    seed("two", 10)
    seed("three", 11)
    seed("outlier", 500)
    seed("old", 501, age=31)
    seed("failed", 502, state="failed")
    seed("second-attempt", 503, retry=True)
    seed("video", 504, selected=replace(route, workload="youtube"))
    seed("different-model", 505, selected=replace(route, model="other"))
    seed("different-region", 506, selected=replace(route, provider_region="different"))
    assert sorted(store.recent_file_timings(route.snapshot_draft())) == [
        ("01:40", 9),
        ("01:40", 10),
        ("01:40", 11),
        ("01:40", 500),
    ]
    rec = record("new-video", "youtube")
    state = rec._media_progress
    state.update("transcribing")
    await controller._estimate_media_transcription(
        rec, state, replace(route, workload="youtube"), 100, time.monotonic() - 3
    )
    assert state.sample.estimated_remaining_seconds == 7
    # The 64-row cap applies before filtering, including unrelated or pending attempts.
    for _ in range(64):
        store.create_attempt(transcript_id="one", workload="file")
    assert store.recent_file_timings(route.snapshot_draft()) == []


@pytest.mark.asyncio
async def test_optional_timings_skip_missing_or_busy_database_without_touching_store(monkeypatch, tmp_path):
    store = TranscriptArtifactStore(tmp_path / "original.db")
    store.close()
    route = freeze_provider_route(workload="file", provider="soniox", language="de")
    path = tmp_path / "read only #1.db"
    monkeypatch.setattr(store, "_db_path", path)
    with pytest.raises(sqlite3.OperationalError):
        store.recent_file_timings(route.snapshot_draft())
    assert not path.exists()
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=DELETE")
        writer.execute("CREATE TABLE fixture(value TEXT)")
        writer.execute("BEGIN EXCLUSIVE")
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                await asyncio.wait_for(asyncio.to_thread(store.recent_file_timings, route.snapshot_draft()), 5.0)
            assert writer.in_transaction
        finally:
            writer.rollback()


@pytest.mark.asyncio
async def test_resume_rate_excludes_reused_parts_and_overlap_and_waits_for_durable_results(monkeypatch, tmp_path):
    windows = (
        openrouter_audio.AudioPartWindow(1, 3, 0, 64_000, 0, 60_000),
        openrouter_audio.AudioPartWindow(2, 3, 56_000, 84_000, 60_000, 80_000),
        openrouter_audio.AudioPartWindow(3, 3, 76_000, 120_000, 80_000, 120_000),
    )
    manifest = openrouter_audio.AudioPartsManifest(120_000, 1024, 512, None, windows)
    source = tmp_path / "source.mp3"
    saved = []
    events = []

    @asynccontextmanager
    async def parts(*_args, **_kwargs):
        async def generate():
            for w in windows:
                yield openrouter_audio.AudioPart(
                    source, w.index, w.count, w.start_ms, w.end_ms, w.core_start_ms, w.core_end_ms
                )

        yield generate()

    async def save(index, _payload):
        saved.append(index)

    def progress(done, total, eta):
        events.append((done, total, eta, tuple(saved)))
        raise RuntimeError("Display unavailable")

    checkpoint = SimpleNamespace(
        load_manifest=AsyncMock(return_value=manifest.to_dict()),
        bind=AsyncMock(return_value=manifest.to_dict()),
        lookup=AsyncMock(side_effect=[{"text": "Already paid."}, None, None]),
        mark_started=AsyncMock(),
        save_success=save,
    )
    monkeypatch.setattr(openrouter_audio, "mp3_audio_parts", parts)
    monkeypatch.setattr(file_transcription_parts, "monotonic", Mock(side_effect=[100, 104, 104, 112]))
    transcribe = AsyncMock(side_effect=[{"text": "Second."}, {"text": "Third."}])
    result = await file_transcription_parts.transcribe_mp3_parts(
        source=source,
        provider="openrouter_stt",
        max_audio_bytes=512,
        request_shape={},
        transcribe=transcribe,
        checkpoint=checkpoint,
        on_part_progress=progress,
    )
    assert result["_scriberChunkCount"] == 3
    assert [call.args[0].index for call in transcribe.await_args_list] == [2, 3]
    assert events == [(1, 3, None, ()), (2, 3, 8, (2,)), (3, 3, None, (2, 3))]


@pytest.mark.parametrize(
    "extra",
    [
        {"phase": "private text"},
        {"filename": "private.wav"},
        {"sampledAt": "not a timestamp"},
        {"phaseStartedAt": "2026-01-01T10:00:00"},
        {"completed": True, "unit": "bytes"},
        {"completed": 5, "total": 3, "unit": "bytes"},
        {"unit": "parts", "completed": 1, "total": 2},
        {"etaSeconds": -1},
        {"estimatedRemainingSeconds": 10},
    ],
)
def test_progress_contract_rejects_unbounded_or_inconsistent_metadata(extra):
    now = datetime.now(UTC).isoformat()
    payload = transcript_progress_event(
        transcript_id="test", transcript_type="youtube", progress=MediaProgressSample("download", now, now)
    )
    validate_event_payload(payload)
    payload["progress"].update(extra)
    with pytest.raises(WSContractError):
        validate_event_payload(payload)


@pytest.mark.asyncio
async def test_progress_snapshot_matches_socket_list_search_and_detail_without_history_writes(controller, monkeypatch):
    rec = record("video", "youtube")
    controller._add_to_history(rec)
    database.save_transcript(rec)
    controller._client_count = 1
    send = AsyncMock()
    invalidate = AsyncMock()
    save = Mock(side_effect=AssertionError("Progress must stay in memory"))
    monkeypatch.setattr(controller, "broadcast", send)
    monkeypatch.setattr(controller, "_broadcast_history_updated", invalidate)
    monkeypatch.setattr(database, "save_transcript", save)
    for _ in range(10):
        controller._publish_media_progress(rec, "download", unit="bytes", completed=12, total=100, eta_seconds=8)
    await controller._control_broadcast_task
    send.assert_awaited_once()
    payload = send.await_args.args[0]
    validate_event_payload(payload)
    assert payload["type"] == "transcript_progress" and payload["transcriptId"] == rec.id
    assert "private" not in str(payload).lower()
    for query in ("", "Private"):
        page = await controller.list_transcripts(query=query)
        assert page["items"][0]["progress"] == payload["progress"]
    assert (await controller.get_transcript(rec.id))["progress"] == payload["progress"]
    assert "progress" not in database.get_transcript(rec.id)
    assert "progress" not in rec.to_public(include_content=True)
    save.assert_not_called()
    invalidate.assert_not_awaited()
    rec.step = "Stopping..."
    assert "progress" not in await controller.get_transcript(rec.id)
    rec.status = "failed"
    rec.step = "Failed"
    assert "progress" not in await controller.get_transcript(rec.id)


@pytest.mark.asyncio
async def test_parallel_jobs_coalesce_independently_and_drop_retired_samples(controller, monkeypatch):
    controller._client_count = 1
    send = AsyncMock()
    monkeypatch.setattr(controller, "broadcast", send)
    first, second, canceled, resumed = (record(str(i)) for i in range(4))
    for rec in (first, second, canceled, resumed):
        controller._add_to_history(rec)
        controller._publish_media_progress(rec, "preparing")
    controller._publish_media_progress(first, "transcribing")
    canceled.step = "Stopping..."
    resumed.reset_transcription_attempt()
    await controller._control_broadcast_task
    sent = {call.args[0]["transcriptId"]: call.args[0]["progress"]["phase"] for call in send.await_args_list}
    assert sent == {first.id: "transcribing", second.id: "preparing"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping", ["Stopping...", "Cancellation pending", "Deleting"])
async def test_progress_setup_and_callbacks_preserve_cancellation(controller, monkeypatch, stopping):
    rec = record()
    rec.step = stopping
    route = freeze_provider_route(workload="file", provider="soniox", language="de")
    schedule = Mock()
    monkeypatch.setattr(controller, "_spawn_detached", schedule)
    step, parts = controller._media_provider_callbacks(rec, route, 100, SimpleNamespace(attempt_number=1))
    step("Uploading audio...")
    parts(1, 3, 10)
    assert rec.step == stopping and rec._media_progress.sample is None
    schedule.assert_not_called()


@pytest.mark.asyncio
async def test_slow_estimate_does_not_block_worker_or_apply_after_timeout(controller, monkeypatch):
    rec = record()
    route = freeze_provider_route(workload="file", provider="soniox", language="de")
    release = threading.Event()
    entered = asyncio.Event()
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    def blocked_read(_route):
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
        loop.call_soon_threadsafe(finished.set)
        return [("01:40", 15)] * 3

    monkeypatch.setattr(controller._transcript_artifacts, "recent_file_timings", blocked_read)
    step, _parts = controller._media_provider_callbacks(rec, route, 100, SimpleNamespace(attempt_number=1))
    try:
        await asyncio.wait_for(entered.wait(), 5.0)
        step("Uploading audio...")
        step("Processing transcription...")
        assert rec._media_progress.sample.phase == "transcribing"
        assert await controller._wait_for_detached_tasks(timeout_seconds=2) == 0
        assert not finished.is_set()
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 5.0)
    assert rec._media_progress.estimated_finish is None


@pytest.mark.asyncio
async def test_unknown_part_keeps_the_request_fence_without_sending_new_audio(controller, monkeypatch):
    reset = AsyncMock()
    monkeypatch.setattr(controller, "_mark_job_provider_request_safe_to_retry", reset)
    await controller._check_provider_request_failure(
        record(),
        "openrouter",
        SimpleNamespace(_provider_request_started=False),
        True,
        TranscriptionPartOutcomeUnknown(),
    )
    reset.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_retry_replaces_measurement_and_old_provider_cannot_restore_it(controller, monkeypatch):
    rec = record()
    database.save_transcript(rec)
    controller._add_to_history(rec)
    store = controller._job_store
    job = store.enqueue(transcript_id=rec.id, job_type=JobType.FILE, payload={})
    assert store.mark_running(job.id)
    controller._remember_job_id(rec.id, job.id)
    route = freeze_provider_route(workload="file", provider="soniox", language="de")
    step, parts = controller._media_provider_callbacks(rec, route, 100, SimpleNamespace(attempt_number=2))
    parts(1, 4, 30)
    monkeypatch.setattr(controller, "_retry_delay_seconds", lambda _: 5)
    monkeypatch.setattr(controller, "_schedule_retry_scan", Mock())
    assert await controller._schedule_retry_if_allowed(rec, TimeoutError("provider timeout"))
    notify = AsyncMock()
    monkeypatch.setattr(controller, "_broadcast_history_updated", notify)
    await controller._finish_media_job(rec, workflow="file", provider="soniox", started_at=time.monotonic())
    notify.assert_awaited_once_with(record=rec, reason="retry_scheduled")
    step("Uploading audio...")
    parts(2, 4, 20)
    sample = (await controller.get_transcript(rec.id))["progress"]
    assert sample["phase"] == "retrying" and sample["etaSeconds"] == 5
    assert set(sample) == {"phase", "phaseStartedAt", "sampledAt", "etaSeconds"}
    assert "progress" not in store.get(job.id).payload


@pytest.mark.asyncio
async def test_youtube_retained_source_has_no_fictitious_download(controller, monkeypatch, tmp_path):
    rec = record("video", "youtube")
    source = tmp_path / "retained.mp3"
    source.write_bytes(b"already downloaded")
    controller._remember_job_id(rec.id, "job")
    monkeypatch.setattr(controller._job_store, "checkpoint_source_path", lambda _: source)
    download = AsyncMock()
    monkeypatch.setattr(web_api, "download_youtube_audio", download)
    assert await controller._youtube_audio_source(rec, "soniox", tmp_path) == source
    assert rec._media_progress.sample is None
    download.assert_not_awaited()


@pytest.mark.asyncio
async def test_youtube_byte_measurements_retry_and_late_hooks_cannot_overwrite_failure(controller, monkeypatch):
    rec = record("video", "youtube")
    controller._add_to_history(rec)
    controller._client_count = 1
    events = []
    invalidate = AsyncMock()
    monkeypatch.setattr(controller, "_enqueue_control_broadcast", events.append)
    monkeypatch.setattr(controller, "_broadcast_history_updated", invalidate)
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _: None)
    late = []

    async def download(_url, *, output_dir, on_progress):
        late.append(on_progress)
        sample = DownloadProgress()
        sample.status = "downloading"
        sample.downloaded_bytes, sample.total_bytes = 100, 1_000
        sample.speed_bytes = 100
        for _ in range(50):
            on_progress(sample)
        await asyncio.sleep(0)
        retry = DownloadProgress()
        retry.status = "retrying"
        retry.retry_delay_seconds = 3
        on_progress(retry)
        on_progress(retry)
        await asyncio.sleep(0)
        uncertain = DownloadProgress()
        uncertain.status = "downloading"
        uncertain.downloaded_bytes, uncertain.total_bytes = 200, 1_000
        uncertain.total_is_estimate = True
        uncertain.eta_seconds = 15
        on_progress(uncertain)
        await asyncio.sleep(0)
        raise YouTubeDownloadError("Synthetic failure")

    monkeypatch.setattr(web_api, "download_youtube_audio", download)
    await controller._run_youtube_transcription(rec, provider="soniox")
    await controller._wait_for_detached_tasks()
    for event in events:
        validate_event_payload(event)
    samples = [event["progress"] for event in events]
    assert [item["phase"] for item in samples] == ["download", "download", "retrying", "download"]
    assert samples[1]["unit"] == "bytes" and samples[1]["completed"] == 100
    assert samples[1]["total"] == 1_000 and samples[1]["etaSeconds"] == 9
    assert samples[2]["etaSeconds"] == 3 and "completed" not in samples[2]
    assert samples[3]["completed"] == 200 and samples[3]["etaSeconds"] == 15 and "total" not in samples[3]
    assert invalidate.await_count == 3  # Start, retry and job completion only.
    late[0](DownloadProgress())
    await asyncio.sleep(0)
    assert rec.status == "failed" and rec.step == "Failed"
    assert "progress" not in await controller.get_transcript(rec.id)
    assert len(events) == len(samples)


@pytest.mark.asyncio
async def test_progress_hook_is_attempt_bound_and_cannot_replay_or_abort_provider(controller, monkeypatch, tmp_path):
    rec = record()
    source = tmp_path / "input.mp3"
    source.write_bytes(b"synthetic")
    controller._add_to_history(rec)
    controller._client_count = 1
    snapshots = []
    hooks = []

    def broken_socket(payload):
        snapshots.append(payload["progress"])
        raise RuntimeError("offline")

    def create_pipeline(**kwargs):
        hooks.append(kwargs)

        async def transcribe(_path):
            kwargs["on_progress"]("Uploading audio...")
            kwargs["on_part_progress"](0, 3, None)
            for _ in range(5):
                kwargs["on_progress"]("Transcribing part 1 of 3...")
            kwargs["on_part_progress"](1, 3, 10)
            kwargs["on_progress"]("Transcribing part 2 of 3...")
            kwargs["on_progress"]("Waiting before retrying transcription...")
            kwargs["on_progress"]("Transcribing part 2 of 3...")
            kwargs["on_progress"]("Retrieving transcript...")
            assert rec._media_progress.sample.phase == "transcribing"
            assert rec._media_progress.sample.completed == 1
            kwargs["on_transcription"]("Synthetic transcript.", True)

        return SimpleNamespace(transcribe_file_direct=transcribe)

    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda _: 100)
    monkeypatch.setattr(web_api, "_create_scriber_pipeline", create_pipeline)
    monkeypatch.setattr(web_api, "supports_direct_file_upload", lambda _: True)
    monkeypatch.setattr(controller, "_enqueue_control_broadcast", broken_socket)
    monkeypatch.setattr(controller, "_broadcast_history_updated", AsyncMock())
    query = Mock(side_effect=sqlite3.OperationalError("locked"))
    monkeypatch.setattr(controller._transcript_artifacts, "recent_file_timings", query)
    await controller._run_file_transcription(rec, source, provider="soniox")
    await controller._wait_for_detached_tasks()
    assert rec.status == "completed" and len(hooks) == 1
    query.assert_called_once()
    assert [s["phase"] for s in snapshots] == [
        "preparing",
        "transcribing",
        "uploading",
        "transcribing",
        "transcribing",
        "retrying",
        "transcribing",
        "finalizing",
    ]
    assert snapshots[-4]["completed"] == 1 and snapshots[-4]["etaSeconds"] == 10
    assert set(snapshots[-3]) == {"phase", "phaseStartedAt", "sampledAt"}
    assert snapshots[-2]["completed"] == 1 and snapshots[-2]["total"] == 3
    assert "etaSeconds" not in snapshots[-2]
    assert "progress" not in await controller.get_transcript(rec.id)
    rec.reset_transcription_attempt()
    rec.status = "processing"
    rec.step = "Queued (resumed)"
    hooks[0]["on_progress"]("Uploading audio...")
    hooks[0]["on_part_progress"](2, 3, 4)
    assert rec.step == "Queued (resumed)" and rec._media_progress.sample is None
