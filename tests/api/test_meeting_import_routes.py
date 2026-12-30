"""Meeting import routes exercised without web_api.create_app.

The durable protocol is driven against the real ``MeetingImportStore`` rather
than a hand-written double: the interesting behaviour here is which state a job
is left in, and a fake store would only assert that the module calls the methods
this module already calls.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from itertools import pairwise
from math import isclose
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api import meeting_import_routes
from src.api.meeting_import_routes import (
    APP_MEETING_IMPORT_SERVICE,
    MeetingImportDeps,
    MeetingImportStorePort,
    register_meeting_import_routes,
)
from src.api.upload_policy import FileUploadLimits, UploadLimit
from src.data.meeting_import_store import MeetingImportRecord, MeetingImportStatus, MeetingImportStore

_MEGABYTE = 1024 * 1024


def _payload(record: Any, *, upload_url: str = "") -> dict[str, Any]:
    payload = {
        "id": record.id,
        "state": record.status.value,
        "sourceFilename": record.source_filename,
        "expectedBytes": record.expected_bytes,
        "receivedBytes": record.received_bytes,
        "meetingId": record.meeting_id or None,
    }
    if upload_url:
        payload["uploadUrl"] = upload_url
    return payload


def _inbox(record: Any) -> dict[str, Any]:
    return {"id": record.id, "state": record.status.value}


class _Harness:
    """The durable store plus the mutable state the deps bundle exposes."""

    def __init__(self, tmp_path: Path) -> None:
        self.store = MeetingImportStore(tmp_path / "imports.db")
        self.storage_root = tmp_path
        self.processing_tasks: dict[str, asyncio.Task[None]] = {}
        self.upload_tasks: dict[str, asyncio.Task[web.Response]] = {}
        self.broadcasts: list[tuple[str, float, str]] = []
        self.scheduled: list[str] = []
        self.shutting_down = False
        self.provider_error: Exception | None = None
        self.schedule_error: Exception | None = None
        self.audio_limit = 32 * _MEGABYTE
        self.video_limit = 64 * _MEGABYTE
        self.audio_limit_label = "32MB"
        self.video_limit_label = "64MB"

    async def _broadcast(self, record: Any, progress: float, status: str) -> None:
        self.broadcasts.append((record.id, progress, status))

    def _schedule(self, import_id: str) -> bool:
        if self.schedule_error is not None:
            raise self.schedule_error
        self.scheduled.append(import_id)
        return True

    def _validate_provider_ready(self, provider: str) -> None:
        if self.provider_error is not None:
            raise self.provider_error

    def deps(self) -> MeetingImportDeps:
        def upload_limits(_provider: str | None, *, source_is_video: bool) -> FileUploadLimits:
            max_bytes = self.video_limit if source_is_video else self.audio_limit
            label = self.video_limit_label if source_is_video else self.audio_limit_label
            return FileUploadLimits(
                source_is_video=source_is_video,
                ingest=UploadLimit(max_bytes, label),
                final_audio=UploadLimit(max_bytes, label),
            )

        return MeetingImportDeps(
            store=self.store,
            broadcast=self._broadcast,
            schedule=self._schedule,
            processing_tasks=self.processing_tasks,
            upload_tasks=self.upload_tasks,
            storage_root=self.storage_root,
            is_shutting_down=lambda: self.shutting_down,
            validate_provider_ready=self._validate_provider_ready,
            upload_limits=upload_limits,
        )

    def complete(self, import_id: str, *, meeting_id: str) -> None:
        """Walk an uploaded job all the way to COMPLETED.

        The store enforces the whole ladder, so a test that needs a finished job
        has to climb it rather than jump; each rung also has artifact
        preconditions attached.
        """
        self.store.transition(import_id, MeetingImportStatus.PROBING)
        self.store.transition(import_id, MeetingImportStatus.PREPARING)
        self.store.mark_prepared(
            import_id,
            relative_path=f"meeting-imports/{import_id}/normalized.wav",
            byte_count=4,
            sha256="0" * 64,
            probe={"durationMs": 1000},
        )
        self.store.transition(import_id, MeetingImportStatus.COMMITTING, meeting_id=meeting_id)
        self.store.transition(import_id, MeetingImportStatus.FINALIZING)
        self.store.transition(import_id, MeetingImportStatus.COMPLETED)

    def create_record(self, *, filename: str = "standup.wav", expected_bytes: int = 8):
        return self.store.create(
            source_filename=filename,
            expected_bytes=expected_bytes,
            profile_snapshot={"id": "default", "language": "de"},
            metadata={"title": "Standup"},
        )


@pytest.fixture
def harness(tmp_path):
    built = _Harness(tmp_path)
    try:
        yield built
    finally:
        built.store.close()


async def _client(harness: _Harness) -> TestClient:
    app = web.Application()
    register_meeting_import_routes(
        app,
        deps=harness.deps,
        record_payload=_payload,
        inbox_payload=_inbox,
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_list_get_unknown_and_legacy_import_routes(harness):
    record = harness.create_record()
    client = await _client(harness)
    try:
        listed = await client.get("/api/meeting-imports", params={"limit": "9999"})
        assert listed.status == 200
        body = await listed.json()
        assert body["limit"] == 50 and body["total"] == 1
        assert set(body["items"][0]) == {"id", "state"}

        bad_limit = await client.get("/api/meeting-imports", params={"limit": "soon"})
        assert bad_limit.status == 400
        assert (await bad_limit.json())["message"] == "Meeting import limit must be a whole number."

        assert (await client.get(f"/api/meeting-imports/{record.id}")).status == 200
        missing = await client.get("/api/meeting-imports/does-not-exist")
        assert missing.status == 404 and (await missing.json())["message"] == "Meeting import not found"
        assert (await client.put("/api/meeting-imports/does-not-exist/content", data=b"abcd")).status == 404
        assert (await client.delete("/api/meeting-imports/does-not-exist")).status == 404

        legacy = await client.post("/api/meetings/import", data=b"")
        assert legacy.status == 410
        legacy_body = await legacy.json()
        assert legacy_body["createUrl"] == "/api/meeting-imports"
        assert "POST /api/meeting-imports" in legacy_body["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_create_validates_payload_provider_and_media_limits(harness):
    harness.audio_limit = 1024
    harness.video_limit = 4096
    harness.audio_limit_label = "reviewed audio label"
    client = await _client(harness)
    try:
        created = await client.post(
            "/api/meeting-imports",
            json={"filename": "Customer interview.webm", "byteSize": 512},
        )
        assert created.status == 201
        created_body = await created.json()
        assert created_body["uploadUrl"] == f"/api/meeting-imports/{created_body['id']}/content"
        assert created_body["state"] == MeetingImportStatus.CREATED.value

        for bad_body, expected_fragment in (
            ({"filename": "notes.txt", "byteSize": 10}, "Unsupported meeting recording type"),
            ({"filename": "a.wav", "byteSize": 0}, "greater than zero"),
            (["not an object"], "Expected JSON object"),
        ):
            rejected = await client.post("/api/meeting-imports", json=bad_body)
            assert rejected.status == 400, f"{bad_body=}"
            assert expected_fragment in (await rejected.json())["message"], f"{bad_body=}"

        too_large_audio = await client.post("/api/meeting-imports", json={"filename": "a.wav", "byteSize": 2048})
        assert too_large_audio.status == 413
        assert (await too_large_audio.json())["message"] == (
            "Meeting recording is too large (max reviewed audio label)."
        )
        accepted_video = await client.post("/api/meeting-imports", json={"filename": "a.mp4", "byteSize": 2048})
        assert accepted_video.status == 201

        harness.provider_error = RuntimeError("Set an OpenAI API key before importing recordings.")
        unconfigured = await client.post("/api/meeting-imports", json={"filename": "a.wav", "byteSize": 10})
        assert unconfigured.status == 400
        assert "OpenAI API key" in (await unconfigured.json())["message"]
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confirmed", "configured"),
    [("onnx_local", "soniox_async"), ("soniox_async", "onnx_local"), ("assemblyai", "soniox_async")],
)
async def test_import_rejects_provider_drift_before_readiness_or_job_creation(
    harness, monkeypatch, confirmed, configured
):
    monkeypatch.setattr(meeting_import_routes.Config, "MEETING_FINAL_PROVIDER", configured)
    harness.provider_error = RuntimeError("The new provider is not ready.")
    client = await _client(harness)
    try:
        body = {
            "filename": "meeting.wav",
            "byteSize": 4,
            "profileId": "soniox-balanced",
            "expectedFinalProvider": confirmed,
        }
        rejected = await client.post("/api/meeting-imports", json=body)
        assert rejected.status == 409
        problem = await rejected.json()
        assert problem["code"] == "meeting_import_provider_changed"
        assert "uploadUrl" not in problem and "id" not in problem
        assert harness.store.list_inbox() == []
        assert not (harness.storage_root / "meeting-imports").exists()
        assert harness.scheduled == []

        # A new explicit confirmation is checked, never treated as a route override.
        body["expectedFinalProvider"] = configured
        not_ready = await client.post("/api/meeting-imports", json=body)
        assert not_ready.status == 400
        assert harness.store.list_inbox() == []
        harness.provider_error = None
        admitted = await client.post("/api/meeting-imports", json=body)
        assert admitted.status == 201
        job = await admitted.json()
        monkeypatch.setattr(meeting_import_routes.Config, "MEETING_FINAL_PROVIDER", confirmed)
        assert (await client.put(job["uploadUrl"], data=b"wave")).status == 202
        assert harness.store.require(job["id"]).profile_snapshot["finalProvider"] == configured
        assert harness.scheduled == [job["id"]]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_provider_confirmation_is_optional_but_malformed_values_do_not_opt_out(harness, monkeypatch):
    monkeypatch.setattr(meeting_import_routes.Config, "MEETING_FINAL_PROVIDER", "onnx_local")
    client = await _client(harness)
    try:
        body = {"filename": "meeting.wav", "byteSize": 4, "profileId": "soniox-balanced"}
        for invalid in (None, False, 0, "", "   ", [], {}):
            rejected = await client.post("/api/meeting-imports", json={**body, "expectedFinalProvider": invalid})
            assert rejected.status == 400, f"{invalid=}"
        assert harness.store.list_inbox() == []
        legacy = await client.post("/api/meeting-imports", json=body)
        assert legacy.status == 201
        assert harness.store.require((await legacy.json())["id"]).profile_snapshot["finalProvider"] == "onnx_local"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_upload_commits_source_once_and_ignores_replayed_body(harness):
    record = harness.create_record(expected_bytes=4)
    client = await _client(harness)
    try:
        assert (await client.put(f"/api/meeting-imports/{record.id}/content", data=b"abcd")).status == 202
        assert (await client.put(f"/api/meeting-imports/{record.id}/content", data=b"zzzz")).status == 202
    finally:
        await client.close()

    persisted = harness.store.require(record.id)
    assert persisted.status == MeetingImportStatus.RECEIVED
    assert (harness.storage_root / persisted.original_relative_path).read_bytes() == b"abcd"
    assert harness.scheduled == [record.id]
    assert harness.upload_tasks == {}


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_fsync_before_discarding_staging(harness, monkeypatch):
    """The handler must not close or delete a file while fsync still owns it."""
    record = harness.create_record(expected_bytes=4)
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    real_fsync = meeting_import_routes.os.fsync

    def blocking_fsync(fd: int) -> None:
        started.set()
        assert release.wait(timeout=5.0)
        real_fsync(fd)
        finished.set()

    monkeypatch.setattr(meeting_import_routes.os, "fsync", blocking_fsync)
    client = await _client(harness)
    request_task = asyncio.create_task(client.put(f"/api/meeting-imports/{record.id}/content", data=b"abcd"))
    try:
        assert await asyncio.to_thread(started.wait, 5.0)
        handler_task = harness.upload_tasks[record.id]
        for _ in range(3):
            handler_task.cancel()
            await asyncio.sleep(0)

        assert not handler_task.done()
        assert not finished.is_set()
        assert (harness.storage_root / "meeting-imports" / record.id).exists()
    finally:
        release.set()
        with suppress(BaseException):
            await request_task
        await client.close()

    assert finished.is_set()
    assert harness.store.require(record.id).status == MeetingImportStatus.FAILED
    assert not (harness.storage_root / "meeting-imports" / record.id).exists()


@pytest.mark.asyncio
async def test_committed_upload_survives_repeated_cancellation_when_status_reread_fails(
    harness,
    monkeypatch,
):
    """A completed mark_received call is enough proof to retain its source."""
    record = harness.create_record(expected_bytes=4)
    mark_committed = threading.Event()
    release_mark_return = threading.Event()
    reread_started = threading.Event()
    release_reread = threading.Event()
    original_mark_received = harness.store.mark_received
    original_require = harness.store.require
    reread_failures = 0

    def committed_mark_received(import_id: str, **kwargs: Any) -> MeetingImportRecord:
        persisted = original_mark_received(import_id, **kwargs)
        mark_committed.set()
        if not release_mark_return.wait(timeout=3.0):
            raise TimeoutError("test did not release the committed mark_received call")
        return persisted

    def failing_status_reread(import_id: str) -> MeetingImportRecord:
        nonlocal reread_failures
        if mark_committed.is_set() and reread_failures == 0:
            reread_started.set()
            if not release_reread.wait(timeout=3.0):
                raise TimeoutError("test did not release the uncertain status reread")
            reread_failures += 1
            raise OSError("transient status read failure")
        return original_require(import_id)

    monkeypatch.setattr(harness.store, "mark_received", committed_mark_received)
    monkeypatch.setattr(harness.store, "require", failing_status_reread)
    client = await _client(harness)
    request_task = asyncio.create_task(client.put(f"/api/meeting-imports/{record.id}/content", data=b"abcd"))
    try:
        assert await asyncio.to_thread(mark_committed.wait, 5.0)
        handler_task = harness.upload_tasks[record.id]
        handler_task.cancel()
        release_mark_return.set()
        assert await asyncio.to_thread(reread_started.wait, 5.0)

        for _ in range(2):
            handler_task.cancel()
            await asyncio.sleep(0)

        assert handler_task.done() is False
    finally:
        release_mark_return.set()
        release_reread.set()
        with suppress(BaseException):
            await request_task
        await client.close()

    persisted = original_require(record.id)
    assert reread_failures == 1
    assert persisted.status == MeetingImportStatus.RECEIVED
    assert (harness.storage_root / persisted.original_relative_path).read_bytes() == b"abcd"
    assert harness.upload_tasks == {}


@pytest.mark.asyncio
async def test_repeated_cancellation_cannot_abandon_failure_settlement_or_staging(harness):
    """Failure broadcast may suspend; cleanup still owns the request to completion."""
    record = harness.create_record(expected_bytes=4)
    body_started = asyncio.Event()
    body_release = asyncio.Event()
    failure_broadcast_started = asyncio.Event()
    failure_broadcast_release = asyncio.Event()

    async def streaming_body():
        yield b"ab"
        body_started.set()
        await body_release.wait()
        yield b"cd"

    async def blocking_broadcast(current, progress: float, status: str) -> None:
        harness.broadcasts.append((current.id, progress, status))
        if status == "Meeting import upload failed":
            failure_broadcast_started.set()
            await failure_broadcast_release.wait()

    harness._broadcast = blocking_broadcast
    client = await _client(harness)
    request_task = asyncio.create_task(client.put(f"/api/meeting-imports/{record.id}/content", data=streaming_body()))
    try:
        await asyncio.wait_for(body_started.wait(), timeout=5.0)
        staging = harness.storage_root / "meeting-imports" / record.id / "source.part"

        async def active_handler() -> asyncio.Task[web.Response]:
            while not staging.exists() or record.id not in harness.upload_tasks:
                await asyncio.sleep(0.01)
            return harness.upload_tasks[record.id]

        handler_task = await asyncio.wait_for(active_handler(), timeout=5.0)
        handler_task.cancel()
        await asyncio.wait_for(failure_broadcast_started.wait(), timeout=5.0)

        for _ in range(2):
            handler_task.cancel()
            await asyncio.sleep(0)

        assert not handler_task.done()
        assert staging.exists()
    finally:
        body_release.set()
        failure_broadcast_release.set()
        with suppress(BaseException):
            await request_task
        await client.close()

    assert harness.store.require(record.id).status == MeetingImportStatus.FAILED
    assert not (harness.storage_root / "meeting-imports" / record.id).exists()


@pytest.mark.asyncio
async def test_cancel_during_failed_size_settlement_does_not_abandon_staging(harness, monkeypatch):
    record = harness.create_record(expected_bytes=3)
    committed, release = threading.Event(), threading.Event()
    real_mark_failed = harness.store.mark_failed

    def blocked_failure(*args, **kwargs):
        result = real_mark_failed(*args, **kwargs)
        committed.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(harness.store, "mark_failed", blocked_failure)

    async def chunks(_size):
        yield b"ab"
        raise OSError("disconnected")

    app = web.Application()
    register_meeting_import_routes(app, deps=harness.deps, record_payload=_payload, inbox_payload=_inbox)
    request = SimpleNamespace(app=app, match_info={"importId": record.id}, content=SimpleNamespace(iter_chunked=chunks))
    task = asyncio.create_task(meeting_import_routes.upload_import(request))
    staging = harness.storage_root / "meeting-imports" / record.id
    try:
        assert await asyncio.to_thread(committed.wait, 5.0)
        assert harness.store.require(record.id).status == MeetingImportStatus.FAILED
        assert (staging / "source.part").read_bytes() == b"ab"
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
        assert not task.done()
        assert harness.upload_tasks[record.id] is task
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not staging.exists()
    assert harness.upload_tasks == {}


def test_startup_removes_terminal_uncommitted_uploads_and_preserves_accepted_sources(harness):
    failed = harness.create_record()
    canceled = harness.create_record()
    accepted = harness.create_record()
    receiving = harness.create_record()
    for record in (failed, canceled, accepted, receiving):
        harness.store.begin_receiving(record.id)
        staging = harness.storage_root / "meeting-imports" / record.id
        staging.mkdir(parents=True)
        (staging / "source.part").write_bytes(b"private audio")
    harness.store.mark_failed(failed.id, error_code="size", error_message="Too large")
    harness.store.request_cancel(canceled.id)
    harness.store.mark_canceled(canceled.id)
    harness.store.mark_received(
        accepted.id,
        relative_path=f"meeting-imports/{accepted.id}/source.wav",
        byte_count=8,
        sha256="a" * 64,
    )
    harness.store.mark_failed(accepted.id, error_code="processing", error_message="Failed after upload")

    meeting_import_routes.cleanup_terminal_upload_staging(harness.store, harness.storage_root)

    for record in (failed, canceled):
        assert not (harness.storage_root / "meeting-imports" / record.id).exists()
    for record in (accepted, receiving):
        assert (harness.storage_root / "meeting-imports" / record.id / "source.part").exists()


@pytest.mark.asyncio
async def test_an_accepted_upload_survives_a_scheduling_failure(harness):
    """The source is committed; the bookkeeping is repaired by startup recovery."""
    record = harness.create_record(expected_bytes=4)
    harness.schedule_error = RuntimeError("event loop is closed")
    client = await _client(harness)
    try:
        response = await client.put(f"/api/meeting-imports/{record.id}/content", data=b"abcd")
        assert response.status == 202
    finally:
        await client.close()

    assert harness.store.require(record.id).status == MeetingImportStatus.RECEIVED


@pytest.mark.asyncio
async def test_a_body_that_does_not_match_the_declared_size_fails_the_job(harness):
    record = harness.create_record(expected_bytes=16)
    client = await _client(harness)
    try:
        response = await client.put(f"/api/meeting-imports/{record.id}/content", data=b"short")
        assert response.status == 409
    finally:
        await client.close()

    assert harness.store.require(record.id).status == MeetingImportStatus.FAILED
    assert not (harness.storage_root / "meeting-imports" / record.id).exists()


@pytest.mark.asyncio
async def test_a_second_concurrent_upload_is_refused_while_the_first_still_owns_the_job(harness):
    record = harness.create_record(expected_bytes=4)
    blocked = asyncio.get_running_loop().create_future()
    harness.upload_tasks[record.id] = asyncio.ensure_future(blocked)
    client = await _client(harness)
    try:
        response = await client.put(f"/api/meeting-imports/{record.id}/content", data=b"abcd")
        assert response.status == 409
        assert "already active" in (await response.json())["message"]
    finally:
        await client.close()
        harness.upload_tasks[record.id].cancel()

    # The refused request must not have touched the job's durable state.
    assert harness.store.require(record.id).status == MeetingImportStatus.CREATED


@pytest.mark.asyncio
async def test_upload_reports_progress_once_per_megabyte(harness):
    record = harness.create_record(expected_bytes=3 * _MEGABYTE)
    client = await _client(harness)
    try:
        response = await client.put(f"/api/meeting-imports/{record.id}/content", data=b"x" * (3 * _MEGABYTE))
        assert response.status == 202
    finally:
        await client.close()

    uploading = [progress for _id, progress, status in harness.broadcasts if status == "Uploading recording"]
    # How many chunks the body arrives in is the transport's business, so the
    # contract is the reporting interval rather than a report count: progress
    # only moves forward, and never by less than the megabyte that triggers it.
    assert uploading
    assert uploading == sorted(uploading)
    steps = [later - earlier for earlier, later in pairwise(uploading)]
    minimum_step = 1 / 3 * 0.85
    assert all(step >= minimum_step or isclose(step, minimum_step, rel_tol=0.0, abs_tol=1e-12) for step in steps)
    # 0.85 is reserved for "upload finished"; streaming progress never passes it.
    assert uploading[-1] <= 0.85


@pytest.mark.asyncio
async def test_cancel_finishes_idle_and_running_jobs_and_removes_staging(harness):
    idle = harness.create_record()
    running = harness.create_record()
    staging = harness.storage_root / "meeting-imports" / running.id
    staging.mkdir(parents=True)
    (staging / "source.part").write_bytes(b"partial")

    async def never_finishes() -> None:
        await asyncio.Event().wait()

    harness.processing_tasks[running.id] = asyncio.create_task(never_finishes())
    client = await _client(harness)
    try:
        assert (await client.delete(f"/api/meeting-imports/{idle.id}")).status == 200
        assert (await client.delete(f"/api/meeting-imports/{running.id}")).status == 200
    finally:
        await client.close()

    assert harness.store.require(idle.id).status == MeetingImportStatus.CANCELED
    assert harness.processing_tasks[running.id].cancelled()
    assert not staging.exists()
    assert harness.broadcasts[-1][2] == "Meeting import canceled"


@pytest.mark.asyncio
async def test_repeated_cancellation_cannot_abandon_committed_cancel_cleanup(harness, monkeypatch):
    record = harness.create_record()
    staging = harness.storage_root / "meeting-imports" / record.id
    staging.mkdir(parents=True)
    (staging / "source.part").write_bytes(b"private audio")
    mark_started = threading.Event()
    release_mark = threading.Event()
    original_mark_canceled = harness.store.mark_canceled

    def blocked_mark_canceled(import_id: str) -> MeetingImportRecord:
        mark_started.set()
        if not release_mark.wait(timeout=3.0):
            raise TimeoutError("test did not release the canceled-state commit")
        return original_mark_canceled(import_id)

    monkeypatch.setattr(harness.store, "mark_canceled", blocked_mark_canceled)
    client = await _client(harness)
    task = asyncio.create_task(
        meeting_import_routes.cancel_import(
            SimpleNamespace(
                app=client.app,
                match_info={"importId": record.id},
            )
        )
    )
    try:
        assert await asyncio.to_thread(mark_started.wait, 5.0)
        for _ in range(3):
            task.cancel()
            await asyncio.sleep(0)
        assert task.done() is False
        assert staging.exists()
    finally:
        release_mark.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    await client.close()

    assert harness.store.require(record.id).status == MeetingImportStatus.CANCELED
    assert not staging.exists()
    assert harness.broadcasts[-1][2] == "Meeting import canceled"


@pytest.mark.asyncio
async def test_cancel_of_a_finished_job_hands_back_the_meeting_it_produced(harness):
    record = harness.create_record(expected_bytes=4)
    client = await _client(harness)
    try:
        await client.put(f"/api/meeting-imports/{record.id}/content", data=b"abcd")
        harness.complete(record.id, meeting_id="meeting-42")

        response = await client.delete(f"/api/meeting-imports/{record.id}")
        assert response.status == 409
        body = await response.json()
        assert body["meetingId"] == "meeting-42"
        assert "already finished" in body["message"]
    finally:
        await client.close()


def test_the_store_port_matches_the_real_meeting_import_store(assert_protocol_contract):
    """The route domain names exactly the durable operations it consumes."""
    assert_protocol_contract(
        MeetingImportStorePort,
        MeetingImportStore,
        methods={
            "begin_receiving",
            "create",
            "list_inbox",
            "mark_canceled",
            "mark_failed",
            "mark_received",
            "request_cancel",
            "require",
            "update_receive_progress",
        },
        returns={
            "begin_receiving": MeetingImportRecord,
            "create": MeetingImportRecord,
            "list_inbox": list[MeetingImportRecord],
            "mark_canceled": MeetingImportRecord,
            "mark_failed": MeetingImportRecord,
            "mark_received": MeetingImportRecord,
            "request_cancel": MeetingImportRecord,
            "require": MeetingImportRecord,
            "update_receive_progress": MeetingImportRecord,
        },
    )


@pytest.mark.asyncio
async def test_create_app_serves_an_import_through_the_real_controller_adapter(tmp_path, monkeypatch):
    """Exercise lazy composition through HTTP, not by inspecting non-null fields."""
    from src import web_api
    from src.web_api import ScriberWebController

    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    store = MeetingImportStore(tmp_path / "composition-imports.db")
    record = store.create(
        source_filename="architecture-review.wav",
        expected_bytes=8,
        profile_snapshot={"id": "default", "language": "de"},
        metadata={"title": "Architecture review"},
    )
    controller = object.__new__(ScriberWebController)
    controller._meeting_import_store = store
    controller._shutting_down = False

    app = web_api.create_app(controller)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get(f"/api/meeting-imports/{record.id}")
        assert response.status == 200
        body = await response.json()
        assert body["id"] == record.id
        assert body["sourceFilename"] == "architecture-review.wav"

        deps = app[APP_MEETING_IMPORT_SERVICE].deps()
        assert deps.store is store
        assert deps.storage_root == tmp_path
        # The registries are created lazily and attached to the real controller,
        # so upload and cancellation requests rendezvous in the same mappings.
        assert controller._meeting_import_upload_tasks is deps.upload_tasks
        assert controller._meeting_import_tasks is deps.processing_tasks
    finally:
        await client.close()
        store.close()
