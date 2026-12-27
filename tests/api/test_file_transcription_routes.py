"""HTTP contract for the File transcription ingest domain."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from loguru import logger
from multidict import MultiDict

from src.api import file_transcription_routes
from src.api.file_transcription_routes import (
    FileTranscriptionControllerPort,
    FileUploadPlan,
    register_file_transcription_routes,
)
from src.api.runtime_routes import APP_SHUTDOWN_EVENT, register_runtime_routes
from src.api.upload_policy import FileUploadLimits, UploadLimit, file_upload_limits
from src.core import logging_setup
from src.data.import_identity import ImportSource
from src.data.job_store import JobStore
from src.transcript_artifacts import FrozenTranscriptionRoute


def _route() -> FrozenTranscriptionRoute:
    return FrozenTranscriptionRoute(
        workload="file",
        source_track="upload",
        provider="assemblyai",
        model="best",
        transport="batch",
        language="auto",
        response_shape="transcript",
        timestamp_mode="none",
        diarization_mode="disabled",
        parser_id="test",
        parser_version="1",
    )


def _plan(*, source_is_video: bool = False) -> FileUploadPlan:
    return FileUploadPlan(
        route=_route(),
        limits=FileUploadLimits(
            source_is_video=source_is_video,
            ingest=UploadLimit(max_bytes=1024 * 1024, label="1MB"),
            final_audio=UploadLimit(max_bytes=512 * 1024, label="512KB"),
        ),
    )


@dataclass
class _PublicRecord:
    id: str = "file-record"
    admission_pending: bool = False

    def to_submission(self) -> dict[str, object]:
        reply: dict[str, object] = {"id": self.id, "status": "processing"}
        if self.admission_pending:
            reply["admissionPending"] = True
        return reply


class _Controller:
    def __init__(self, root: Path, *, plan: FileUploadPlan | None = None) -> None:
        self._root = root
        self._plan = plan or _plan()
        self.started: list[tuple[Path, str, FileUploadPlan]] = []
        self.started_ids: list[str | None] = []
        self.sources: list[ImportSource | None] = []
        self.check_import_duplicate = AsyncMock()
        self.resume_checkpointed_transcription = AsyncMock(return_value=True)

    @property
    def file_upload_root(self) -> Path:
        return self._root

    def plan_file_upload(self, *, source_is_video: bool) -> FileUploadPlan:
        assert source_is_video == self._plan.source_is_video
        return self._plan

    async def start_file_transcription(
        self,
        file_path: Path,
        original_filename: str,
        *,
        plan: FileUploadPlan,
        transcript_id: str | None = None,
        import_source: ImportSource | None = None,
    ) -> _PublicRecord:
        self.started.append((file_path, original_filename, plan))
        self.started_ids.append(transcript_id)
        self.sources.append(import_source)
        return _PublicRecord(id=transcript_id or "file-record")


async def _client(controller: _Controller) -> TestClient:
    app = web.Application()
    register_file_transcription_routes(app, controller=controller)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.fixture
def captured_file_logs(monkeypatch):
    monkeypatch.setattr(logging_setup, "_LOGGING_ENABLED", True)
    messages: list[str] = []
    sink = logger.add(
        lambda message: messages.append(str(message)),
        serialize=True,
        filter=lambda record: (
            record["extra"].get("workflow") == "file" or record["name"] == file_transcription_routes.__name__
        ),
    )
    try:
        yield messages
    finally:
        logger.remove(sink)


def _assert_upload_events(messages: list[str], correlation_id: str) -> list[dict]:
    events = [json.loads(message)["record"]["extra"] for message in messages]
    assert events
    assert UUID(hex=correlation_id).hex == correlation_id
    assert {event["trace_id"] for event in events} == {correlation_id}
    assert {event["transcript_id"] for event in events} == {correlation_id}
    assert all(0 <= event["duration_ms"] <= 86_400_000 for event in events if "duration_ms" in event)
    return events


@pytest.mark.asyncio
async def test_upload_exposes_an_unconfirmed_queue_write_only_in_the_submission_reply(tmp_path):
    controller = _Controller(tmp_path / "files")
    controller.start_file_transcription = AsyncMock(return_value=_PublicRecord(admission_pending=True))
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"RIFF-WAVE", filename="accepted.wav", content_type="audio/wav")
        response = await client.post("/api/file/transcribe", data=form)
        assert response.status == 200
        assert (await response.json())["admissionPending"] is True
        controller.start_file_transcription.assert_awaited_once()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_file_upload_reaches_durable_admission_through_the_domain_route(
    tmp_path: Path, captured_file_logs
) -> None:
    controller = _Controller(tmp_path / "files")
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"RIFF-WAVE", filename="admitted.wav", content_type="audio/wav")
        response = await client.post("/api/file/transcribe", data=form)
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 200
    correlation_id = response.headers["X-Scriber-Correlation-Id"]
    assert payload == {"id": correlation_id, "status": "processing"}
    assert controller.started_ids == [correlation_id]
    assert len(controller.started) == 1
    admitted_path, admitted_name, admitted_plan = controller.started[0]
    assert admitted_path.read_bytes() == b"RIFF-WAVE"
    assert admitted_name == "admitted.wav"
    assert admitted_plan is controller._plan
    assert controller.sources == [ImportSource("file", hashlib.sha256(b"RIFF-WAVE").digest())]
    controller.check_import_duplicate.assert_not_awaited()
    assert admitted_path.parent.name == correlation_id
    events = _assert_upload_events(captured_file_logs, correlation_id)
    assert events[-1]["event"] == "file.upload.completed"
    assert events[-1]["outcome"] == "success"
    assert {event["stage"] for event in events} >= {"admission", "streaming", "preparation", "handoff"}
    assert "admitted.wav" not in "".join(captured_file_logs)
    assert "RIFF-WAVE" not in "".join(captured_file_logs)
    assert file_transcription_routes._UPLOAD_CORRELATION_ID.get() is None


@pytest.mark.asyncio
async def test_update_waits_from_first_multipart_read_through_handoff_after_client_timeout(monkeypatch, tmp_path):
    class ProductionServer(TestServer):
        async def _make_runner(self, **kwargs):
            # TestServer normally cancels the handler on disconnect. Use
            # run_server's AppRunner behavior for a timed-out WebView.
            kwargs["handler_cancellation"] = False
            return await super()._make_runner(**kwargs)

    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "fixture")
    revision = "a" * 64
    controller = _Controller(tmp_path / "files")
    controller.get_update_readiness = AsyncMock(return_value={"idle": True, "revision": revision})
    stages = [(asyncio.Event(), asyncio.Event()) for _ in range(3)]
    finished = asyncio.Event()
    stop = asyncio.Event()
    multipart = web.Request.multipart
    handoff = controller.start_file_transcription

    async def barrier(index):
        entered, release = stages[index]
        entered.set()
        await release.wait()

    async def first_read(request):
        await barrier(0)
        return await multipart(request)

    async def prepare(path, **_kwargs):
        await barrier(1)
        return path

    async def enqueue(*args, **kwargs):
        await barrier(2)
        return await handoff(*args, **kwargs)

    @web.middleware
    async def observe(request, handler):
        try:
            return await handler(request)
        finally:
            if request.path == "/api/file/transcribe":
                finished.set()

    monkeypatch.setattr(web.Request, "multipart", first_read)
    monkeypatch.setattr(file_transcription_routes, "maybe_compress_audio_upload", prepare)
    monkeypatch.setattr(controller, "start_file_transcription", enqueue)
    app = web.Application(middlewares=[observe])
    register_runtime_routes(app, controller=controller)
    register_file_transcription_routes(app, controller=controller)
    app[APP_SHUTDOWN_EVENT] = stop
    client = TestClient(ProductionServer(app))
    await client.start_server()
    form = FormData()
    form.add_field("file", b"RIFF-WAVE", filename="admitted.wav", content_type="audio/wav")
    upload = asyncio.create_task(client.post("/api/file/transcribe", data=form))
    try:
        async with asyncio.timeout(10):
            for index, (entered, release) in enumerate(stages):
                await entered.wait()
                if index == 1:
                    upload.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await upload
                snapshot = await (await client.get("/api/runtime/update-readiness")).json()
                assert snapshot == {"apiVersion": "1", "idle": False, "revision": None}
                refused = await client.post(
                    "/api/runtime/update-reservation",
                    headers={"X-Scriber-Token": "fixture"},
                    json={"apiVersion": "1", "revision": revision},
                )
                assert refused.status == 409 and not stop.is_set()
                release.set()
            await finished.wait()
            assert len(controller.started) == 1
            assert (await (await client.get("/api/runtime/update-readiness")).json())["idle"]
    finally:
        for _, release in stages:
            release.set()
        await asyncio.gather(upload, return_exceptions=True)
        await client.close()


@pytest.mark.asyncio
async def test_provider_mp3_bypasses_lossy_ingest_compression(monkeypatch, tmp_path):
    compressor = AsyncMock(side_effect=AssertionError("An MP3 must reach the chunking adapter unchanged"))
    monkeypatch.setattr(file_transcription_routes, "maybe_compress_audio_upload", compressor)
    for provider in ("openrouter_stt", "azure_mai", "soniox", "soniox_async"):
        route = replace(_route(), provider=provider, model="microsoft/mai-transcribe-2")
        plan = FileUploadPlan(route=route, limits=file_upload_limits(provider, source_is_video=False))
        controller = _Controller(tmp_path / provider, plan=plan)
        client = await _client(controller)
        try:
            form = FormData()
            form.add_field("file", b"original-mp3", filename="recording.mp3", content_type="audio/mpeg")
            response = await client.post("/api/file/transcribe", data=form)
            assert response.status == 200, f"{provider=}"
        finally:
            await client.close()
        assert controller.started[0][0].read_bytes() == b"original-mp3", f"{provider=}"
    compressor.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("audio_bytes, expected_status", [(4, 200), (9, 413)])
async def test_large_video_is_admitted_by_its_extracted_audio(monkeypatch, tmp_path, audio_bytes, expected_status):
    monkeypatch.setenv("SCRIBER_UPLOAD_MAX_BYTES", "8")
    plan = FileUploadPlan(route=_route(), limits=file_upload_limits("assemblyai", source_is_video=True))
    controller = _Controller(tmp_path / "files", plan=plan)

    class VideoField:
        name = "file"
        filename = "large-video.mp4"

        def __init__(self):
            self.chunks = iter([b"bounded-video-chunk", b""])

        async def read_chunk(self, *, size):
            return next(self.chunks)

    async def fields():
        yield VideoField()

    # A large declared video must reach the bounded stream writer, not the old
    # Content-Length pre-rejection. No multi-GB allocation is needed by the test.
    request = SimpleNamespace(
        query=MultiDict(),
        content_type="multipart/form-data",
        content_length=3 * 1024**3,
        multipart=AsyncMock(return_value=fields()),
        app={file_transcription_routes.APP_FILE_TRANSCRIPTION_SERVICE: SimpleNamespace(controller=controller)},
    )

    async def extract(path, root):
        assert path.read_bytes() == b"bounded-video-chunk"
        audio = root / "prepared.webm"
        audio.write_bytes(b"a" * audio_bytes)
        return audio

    monkeypatch.setattr(file_transcription_routes, "extract_audio_from_video", extract)
    monkeypatch.setattr(
        file_transcription_routes, "maybe_compress_audio_upload", AsyncMock(side_effect=lambda path, **_: path)
    )
    response = await file_transcription_routes.transcribe_file(request)
    assert response.status == expected_status
    if expected_status == 200:
        path, name, admitted_plan = controller.started[0]
        assert path.read_bytes() == b"a" * audio_bytes
        assert name == "large-video.mp4"
        assert not (path.parent / name).exists()
        assert admitted_plan.final_audio_max_bytes == 8
    else:
        assert controller.started == []
        assert list(controller.file_upload_root.iterdir()) == []


@pytest.mark.asyncio
async def test_parallel_video_preparations_keep_separate_sources_and_jobs(monkeypatch, tmp_path, captured_file_logs):
    controller = _Controller(tmp_path / "files", plan=_plan(source_is_video=True))
    entered: list[Path] = []
    both_entered = asyncio.Event()

    async def extract(path, root):
        entered.append(path)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=5)
        audio = root / "prepared.webm"
        audio.write_bytes(path.read_bytes())
        return audio

    monkeypatch.setattr(file_transcription_routes, "extract_audio_from_video", extract)
    client = await _client(controller)
    try:
        forms = []
        for name in ("first", "second"):
            form = FormData()
            form.add_field("file", name.encode(), filename=f"{name}.mp4", content_type="video/mp4")
            forms.append(form)
        responses = await asyncio.gather(*(client.post("/api/file/transcribe", data=form) for form in forms))
        assert [response.status for response in responses] == [200, 200]
    finally:
        await client.close()
    assert len({path.parent for path, _, _ in controller.started}) == 2
    assert {path.read_bytes() for path, _, _ in controller.started} == {b"first", b"second"}
    response_ids = {response.headers["X-Scriber-Correlation-Id"] for response in responses}
    assert response_ids == set(controller.started_ids)
    for correlation_id in response_ids:
        messages = [
            message
            for message in captured_file_logs
            if json.loads(message)["record"]["extra"].get("trace_id") == correlation_id
        ]
        events = _assert_upload_events(messages, correlation_id)
        assert events[-1]["outcome"] == "success"


def test_unbounded_video_evidence_roundtrips_and_legacy_bounds_are_preserved(monkeypatch):
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_BYTES", raising=False)
    plan = FileUploadPlan(route=_route(), limits=file_upload_limits("assemblyai", source_is_video=True))
    evidence = plan.durable_evidence()
    assert evidence["ingestMaxBytes"] is None
    assert FileUploadPlan.from_durable_evidence(route=_route(), evidence=evidence) == plan

    audio_plan = FileUploadPlan(
        route=_route(),
        limits=FileUploadLimits(
            source_is_video=False,
            ingest=UploadLimit(2_200_000_000, "2.2GB"),
            final_audio=UploadLimit(2_200_000_000, "2.2GB"),
        ),
    )
    assert FileUploadPlan.from_durable_evidence(route=_route(), evidence=audio_plan.durable_evidence()) == audio_plan

    for version in (1, 2):
        legacy = {**evidence, "schemaVersion": version, "ingestMaxBytes": 2 * 1024**3, "ingestLimitLabel": "2GB"}
        assert FileUploadPlan.from_durable_evidence(route=_route(), evidence=legacy).ingest_max_bytes == 2 * 1024**3
    with pytest.raises(ValueError):
        FileUploadPlan.from_durable_evidence(route=_route(), evidence={**evidence, "sourceKind": "audio"})
    with pytest.raises(ValueError):
        FileUploadPlan.from_durable_evidence(route=_route(), evidence={**evidence, "finalAudioMaxBytes": None})


@pytest.mark.asyncio
async def test_full_disk_returns_actionable_error_and_cleans_partial_upload(monkeypatch, tmp_path):
    controller = _Controller(tmp_path / "files")

    async def disk_full(_field, path, **_kwargs):
        path.write_bytes(b"partial")
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(file_transcription_routes, "write_upload_stream_to_disk", disk_full)
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"audio", filename="audio.wav")
        response = await client.post("/api/file/transcribe", data=form)
        assert response.status == 507
        assert await response.json() == {
            "message": "Not enough disk space to prepare this file.",
            "correlationId": response.headers["X-Scriber-Correlation-Id"],
        }
    finally:
        await client.close()
    assert controller.started == []
    assert list(controller.file_upload_root.iterdir()) == []


@pytest.mark.asyncio
async def test_bad_content_type_and_empty_upload_are_rejected_with_correlation(
    tmp_path: Path, captured_file_logs
) -> None:
    controller = _Controller(tmp_path / "files")
    client = await _client(controller)
    try:
        bad = await client.post("/api/file/transcribe", json={"filename": "private.wav"})
        bad_payload = await bad.json()
        assert bad.status == 400
        bad_cid = bad.headers["X-Scriber-Correlation-Id"]
        assert bad_payload == {"message": "Expected multipart/form-data", "correlationId": bad_cid}
        assert not controller.file_upload_root.exists()
        assert "private.wav" not in "".join(captured_file_logs)

        form = FormData()
        form.add_field("file", b"", filename="empty.wav", content_type="audio/wav")
        empty = await client.post("/api/file/transcribe", data=form)
        empty_payload = await empty.json()
        assert empty.status == 400
        assert empty_payload == {
            "message": "Uploaded file is empty",
            "correlationId": empty.headers["X-Scriber-Correlation-Id"],
        }
    finally:
        await client.close()

    assert controller.started == []
    assert list(controller.file_upload_root.iterdir()) == []


@pytest.mark.asyncio
async def test_unexpected_start_failure_is_redacted_after_ownership_handoff(
    monkeypatch,
    tmp_path: Path,
    captured_file_logs,
) -> None:
    controller = _Controller(tmp_path / "files")
    monkeypatch.setattr(
        controller,
        "start_file_transcription",
        AsyncMock(side_effect=OSError(r"C:\Users\Alice\private.wav token=top-secret")),
    )
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"RIFF-WAVE", filename="private.wav", content_type="audio/wav")
        response = await client.post("/api/file/transcribe", data=form)
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 500
    correlation_id = response.headers["X-Scriber-Correlation-Id"]
    assert payload == {"message": "Failed to process file upload", "correlationId": correlation_id}
    assert controller.start_file_transcription.await_args.kwargs["transcript_id"] == correlation_id
    events = _assert_upload_events(captured_file_logs, correlation_id)
    assert events[-1]["outcome"] == "failure"
    assert events[-1]["meta"] == {"status": 500, "phase": "handoff"}
    assert "top-secret" not in "".join(captured_file_logs)
    assert "private.wav" not in "".join(captured_file_logs)
    handed_off_path = controller.start_file_transcription.await_args.args[0]
    assert handed_off_path.is_file()


@pytest.mark.asyncio
async def test_video_extraction_failure_is_redacted(monkeypatch, tmp_path: Path, captured_file_logs) -> None:
    controller = _Controller(tmp_path / "files", plan=_plan(source_is_video=True))
    monkeypatch.setattr(
        file_transcription_routes,
        "extract_audio_from_video",
        AsyncMock(side_effect=RuntimeError(r"C:\Users\Alice\private.mp4 token=top-secret")),
    )
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"video", filename="private.mp4", content_type="video/mp4")
        response = await client.post("/api/file/transcribe", data=form)
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 500
    correlation_id = response.headers["X-Scriber-Correlation-Id"]
    assert payload == {"message": "Failed to extract audio from video.", "correlationId": correlation_id}
    events = _assert_upload_events(captured_file_logs, correlation_id)
    assert any(event["stage"] == "cleanup" and event["outcome"] == "success" for event in events)
    assert events[-1]["error_category"] == "extraction_failed"
    assert "top-secret" not in "".join(captured_file_logs)
    assert "private.mp4" not in "".join(captured_file_logs)


@pytest.mark.asyncio
async def test_compression_fallback_keeps_upload_correlation_without_logging_source_or_exception(
    monkeypatch, tmp_path: Path, captured_file_logs
) -> None:
    controller = _Controller(tmp_path / "files")
    monkeypatch.setattr(file_transcription_routes, "UPLOAD_COMPRESSION_THRESHOLD_BYTES", 1)
    monkeypatch.setattr(
        file_transcription_routes,
        "_transcode_media_to_webm_audio",
        AsyncMock(side_effect=RuntimeError("private-source.wav token=compression-secret")),
    )
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"private-audio-data", filename="private-source.wav", content_type="audio/wav")
        response = await client.post("/api/file/transcribe", data=form)
        assert response.status == 200
    finally:
        await client.close()

    events = _assert_upload_events(captured_file_logs, response.headers["X-Scriber-Correlation-Id"])
    assert any(event.get("error_category") == "compression_failed" for event in events)
    assert events[-1]["outcome"] == "success"
    assert "compression-secret" not in "".join(captured_file_logs)
    assert "private-source.wav" not in "".join(captured_file_logs)
    assert "private-audio-data" not in "".join(captured_file_logs)


@pytest.mark.asyncio
async def test_upload_cancellation_is_correlated_through_workspace_cleanup(tmp_path: Path, captured_file_logs) -> None:
    controller = _Controller(tmp_path / "files")

    async def fields():
        yield SimpleNamespace(
            name="file",
            filename="private-source.wav",
            read_chunk=AsyncMock(side_effect=asyncio.CancelledError),
        )

    request = SimpleNamespace(
        query=MultiDict(),
        content_type="multipart/form-data",
        content_length=None,
        multipart=AsyncMock(return_value=fields()),
        app={file_transcription_routes.APP_FILE_TRANSCRIPTION_SERVICE: SimpleNamespace(controller=controller)},
    )
    with pytest.raises(asyncio.CancelledError):
        await file_transcription_routes.transcribe_file(request)

    correlation_id = json.loads(captured_file_logs[0])["record"]["extra"]["trace_id"]
    events = _assert_upload_events(captured_file_logs, correlation_id)
    assert {event["stage"] for event in events} >= {"cancelled", "cleanup", "completed"}
    assert events[-1]["outcome"] == "cancelled"
    assert events[-1]["meta"]["status"] == 499
    assert controller.started == []
    assert list(controller.file_upload_root.iterdir()) == []
    assert file_transcription_routes._UPLOAD_CORRELATION_ID.get() is None
    assert "private-source.wav" not in "".join(captured_file_logs)


@pytest.mark.asyncio
async def test_oversized_upload_stays_413_when_first_cleanup_attempt_fails(
    monkeypatch, tmp_path: Path, captured_file_logs
) -> None:
    plan = FileUploadPlan(
        route=_route(),
        limits=FileUploadLimits(
            source_is_video=False,
            ingest=UploadLimit(4, "4 bytes"),
            final_audio=UploadLimit(4, "4 bytes"),
        ),
    )
    controller = _Controller(tmp_path / "files", plan=plan)
    real_remove = file_transcription_routes.remove_tree_if_exists
    cleanup_calls = 0

    async def fail_first_cleanup(path: Path) -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            raise OSError("private-source.wav token=cleanup-secret")
        await real_remove(path)

    monkeypatch.setattr(file_transcription_routes, "remove_tree_if_exists", fail_first_cleanup)
    client = await _client(controller)
    try:
        form = FormData()
        form.add_field("file", b"12345", filename="oversized.wav", content_type="audio/wav")
        response = await client.post("/api/file/transcribe", data=form)
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 413
    correlation_id = response.headers["X-Scriber-Correlation-Id"]
    assert payload == {"message": "File too large (max raw upload 4 bytes).", "correlationId": correlation_id}
    assert cleanup_calls == 2
    events = _assert_upload_events(captured_file_logs, correlation_id)
    assert [event["outcome"] for event in events if event["stage"] == "cleanup"] == ["failure", "success"]
    assert events[-1]["outcome"] == "rejected"
    assert "cleanup-secret" not in "".join(captured_file_logs)
    assert "private-source.wav" not in "".join(captured_file_logs)


@pytest.mark.asyncio
async def test_workspace_cleanup_retries_before_delivering_repeated_cancellation(
    monkeypatch,
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "incomplete-upload"
    workspace.mkdir()
    (workspace / "source.part").write_bytes(b"partial")
    cleanup_started = threading.Event()
    allow_cleanup_failure = threading.Event()
    cleanup_calls = 0
    real_remove = file_transcription_routes.remove_tree_if_exists

    def blocking_failure() -> None:
        cleanup_started.set()
        if not allow_cleanup_failure.wait(timeout=3):
            raise TimeoutError("cleanup failure gate was not released")
        raise OSError("workspace is temporarily locked")

    async def fail_once_then_remove(path: Path) -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        if cleanup_calls == 1:
            await file_transcription_routes.await_with_delayed_cancellation(asyncio.to_thread(blocking_failure))
            return
        await real_remove(path)

    monkeypatch.setattr(
        file_transcription_routes,
        "remove_tree_if_exists",
        fail_once_then_remove,
    )
    cleanup_task = asyncio.create_task(file_transcription_routes._cleanup_unowned_workspace(workspace))
    assert await asyncio.to_thread(cleanup_started.wait, 5.0)

    cleanup_task.cancel()
    cleanup_task.cancel()
    await asyncio.sleep(0)
    assert not cleanup_task.done()
    allow_cleanup_failure.set()

    with pytest.raises(asyncio.CancelledError):
        await cleanup_task

    assert cleanup_calls == 2
    assert not workspace.exists()


@pytest.mark.asyncio
async def test_compression_uses_admitted_limit_and_keeps_original_if_not_smaller(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(file_transcription_routes, "UPLOAD_COMPRESSION_THRESHOLD_BYTES", 10_000)
    upload_path = tmp_path / "over-provider-limit.mp3"
    upload_path.write_bytes(b"x" * 4096)

    async def shrink(source_path, target_path, *, bitrate):
        assert source_path == upload_path
        assert bitrate == file_transcription_routes.COMPRESSED_AUDIO_BITRATE
        target_path.write_bytes(b"y" * 1024)
        return target_path

    monkeypatch.setattr(file_transcription_routes, "_transcode_media_to_webm_audio", shrink)
    result = await file_transcription_routes.maybe_compress_audio_upload(upload_path, max_bytes=2048)
    assert result.suffix == ".webm" and result.read_bytes() == b"y" * 1024
    assert not upload_path.exists()

    monkeypatch.setattr(file_transcription_routes, "UPLOAD_COMPRESSION_THRESHOLD_BYTES", 2048)
    wav_path = tmp_path / "large.wav"
    wav_path.write_bytes(b"x" * 4096)

    async def grow(_source_path, target_path, *, bitrate):
        target_path.write_bytes(b"y" * 8192)
        return target_path

    monkeypatch.setattr(file_transcription_routes, "_transcode_media_to_webm_audio", grow)
    assert await file_transcription_routes.maybe_compress_audio_upload(wav_path) == wav_path
    assert wav_path.exists()


def test_file_route_port_matches_the_production_controller(assert_protocol_contract) -> None:
    from src.web_api import ScriberWebController

    assert_protocol_contract(
        FileTranscriptionControllerPort,
        ScriberWebController,
        methods={
            "plan_file_upload",
            "check_import_duplicate",
            "start_file_transcription",
            "resume_checkpointed_transcription",
        },
        properties={"file_upload_root"},
        returns={
            "plan_file_upload": FileUploadPlan,
            "check_import_duplicate": type(None),
            "resume_checkpointed_transcription": bool,
        },
    )


@pytest.mark.usefixtures("controller_database")
@pytest.mark.asyncio
async def test_composition_queues_the_same_provider_route_used_for_admission(monkeypatch, tmp_path: Path) -> None:
    """A circuit change while bytes arrive must not change the admitted route."""

    from src import web_api

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path / "data"))
    store = JobStore(db_path=tmp_path / "jobs.db")
    controller = web_api.ScriberWebController(asyncio.get_running_loop(), job_store=store)
    controller._downloads_dir = tmp_path / "downloads"
    selected_providers = iter(("assemblyai", "smallest"))
    monkeypatch.setattr(controller, "_select_available_provider", lambda: next(selected_providers))
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _provider: None)
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda _path: 1.0)
    monkeypatch.setattr(controller, "_schedule_file_job", lambda *_args, **_kwargs: None)

    client = TestClient(TestServer(web_api.create_app(controller)))
    await client.start_server()
    try:
        form = FormData()
        form.add_field(
            "file",
            b"RIFF\x00\x00\x00\x00WAVEfmt ",
            filename="admitted.wav",
            content_type="audio/wav",
        )
        response = await client.post("/api/file/transcribe", data=form)
        payload = await response.json()
        job = store.get_by_transcript_id(str(payload.get("id") or ""))
    finally:
        await client.close()

    assert response.status == 200, payload
    assert job is not None
    assert job.payload["executionRoute"]["provider"] == "assemblyai"


class _ChunkUploadField:
    def __init__(self, chunks: list[bytes]):
        self._chunks = list(chunks)

    async def read_chunk(self, *, size: int) -> bytes:
        del size
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


@pytest.mark.asyncio
async def test_resume_file_correlates_success_and_redacts_ineligible_or_unexpected_errors(
    tmp_path: Path, captured_file_logs
) -> None:
    controller = _Controller(tmp_path)
    transcript_id = "a" * 32
    client = await _client(controller)
    try:
        ok = await client.post(f"/api/transcripts/{transcript_id}/resume-file")
        assert ok.status == 202
        assert await ok.json() == {"success": True, "id": transcript_id}
        assert ok.headers["X-Scriber-Correlation-Id"] == transcript_id
        controller.resume_checkpointed_transcription.assert_awaited_once_with(transcript_id)
        assert controller.started == []

        for outcome in (False, ValueError("Private C:/source/changed.wav")):
            captured_file_logs.clear()
            if isinstance(outcome, Exception):
                controller.resume_checkpointed_transcription.side_effect = outcome
            else:
                controller.resume_checkpointed_transcription.side_effect = None
                controller.resume_checkpointed_transcription.return_value = outcome
            rejected = await client.post(f"/api/transcripts/{transcript_id}/resume-file")
            assert rejected.status == 409
            assert await rejected.json() == {
                "message": "This transcription cannot be safely resumed from its saved progress.",
                "correlationId": transcript_id,
            }
            events = _assert_upload_events(captured_file_logs, transcript_id)
            assert events[-1]["outcome"] == "rejected"
            assert "changed.wav" not in "".join(captured_file_logs)

        controller.resume_checkpointed_transcription.side_effect = RuntimeError(
            "private-source.wav token=resume-secret"
        )
        for candidate_id in (transcript_id, "private-source.wav"):
            captured_file_logs.clear()
            failed = await client.post(f"/api/transcripts/{candidate_id}/resume-file")
            assert failed.status == 500
            cid = failed.headers["X-Scriber-Correlation-Id"]
            assert await failed.json() == {"message": "Failed to resume transcription.", "correlationId": cid}
            events = [json.loads(message)["record"]["extra"] for message in captured_file_logs]
            assert UUID(hex=cid).hex == cid and events[-1]["trace_id"] == cid
            if candidate_id == transcript_id:
                assert cid == transcript_id and events[-1]["transcript_id"] == transcript_id
            else:
                assert "transcript_id" not in events[-1]
            assert "private-source.wav" not in "".join(captured_file_logs)
            assert "resume-secret" not in "".join(captured_file_logs)
    finally:
        await client.close()


def test_multipart_content_length_allows_framing_overhead_at_file_limit():
    file_limit = 25 * 1024 * 1024

    assert (
        file_transcription_routes._multipart_request_is_definitely_oversized(
            file_limit + file_transcription_routes._MULTIPART_CONTENT_LENGTH_ALLOWANCE_BYTES,
            file_limit=file_limit,
        )
        is False
    )
    assert (
        file_transcription_routes._multipart_request_is_definitely_oversized(
            file_limit + file_transcription_routes._MULTIPART_CONTENT_LENGTH_ALLOWANCE_BYTES + 1,
            file_limit=file_limit,
        )
        is True
    )


@pytest.mark.asyncio
async def test_write_upload_stream_batches_writes_and_stops_before_oversized_chunk(monkeypatch, tmp_path):
    oversized = tmp_path / "oversized.bin"
    bytes_read, too_large = await file_transcription_routes.write_upload_stream_to_disk(
        _ChunkUploadField([b"abc", b"def"]),
        oversized,
        max_bytes=4,
    )
    assert (bytes_read, too_large) == (6, True)
    assert oversized.read_bytes() == b"abc"

    batched = tmp_path / "batched.bin"
    chunks = [bytes((index, index + 1)) for index in range(0, 20, 2)]
    real_to_thread = asyncio.to_thread
    write_calls = 0
    written: list[list[bytes]] = []

    async def tracking_to_thread(func, /, *args, **kwargs):
        nonlocal write_calls
        if getattr(func, "__name__", "") == "write":
            write_calls += 1
            written.append(args[0])
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(file_transcription_routes.asyncio, "to_thread", tracking_to_thread)
    bytes_read, too_large = await file_transcription_routes.write_upload_stream_to_disk(
        _ChunkUploadField(chunks),
        batched,
        max_bytes=64,
        chunk_size=2,
        write_batch_size=6,
    )
    assert (bytes_read, too_large) == (20, False)
    assert batched.read_bytes() == b"".join(chunks)
    assert write_calls == 4
    # The event loop only hands over the received chunks. The worker joins them.
    assert [id(chunk) for batch in written for chunk in batch] == [id(chunk) for chunk in chunks]


@pytest.mark.asyncio
async def test_original_digest_updates_in_each_write_worker_without_reopening_the_upload(monkeypatch, tmp_path):
    digest = hashlib.sha256()
    chunks = [b"a\x00", b"\xffb", b"cd", b"ef", b"gh"]
    events = []
    loop_thread = threading.get_ident()

    class Writer:
        def write(self, data):
            events.append(("write", threading.get_ident(), data))
            return len(data)

        def close(self):
            events.append(("close", threading.get_ident(), None))

    def open_once(path, mode):
        assert path == tmp_path / "source.mp4" and mode == "wb"
        assert not events
        return Writer()

    def update(data):
        events.append(("hash", threading.get_ident(), data))
        digest.update(data)

    monkeypatch.setattr(file_transcription_routes, "open", open_once, raising=False)
    result = await file_transcription_routes.write_upload_stream_to_disk(
        _ChunkUploadField(chunks.copy()),
        tmp_path / "source.mp4",
        max_bytes=None,
        chunk_size=2,
        write_batch_size=4,
        on_write=update,
    )
    assert result == (10, False)
    assert digest.digest() == hashlib.sha256(b"".join(chunks)).digest()
    assert [op for op, _, _ in events] == ["write", "hash"] * 3 + ["close"]
    for (_, worker, batch), (_, updating, hashed) in zip(events[:-1:2], events[1::2], strict=True):
        assert worker == updating != loop_thread
        assert batch is hashed and len(batch) <= 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_length, chunks, expected_status, read_count",
    [
        (2 * 1024**2, [], 413, 0),
        (None, [b"1234", b"56789", b"not reached"], 413, 2),
        (None, [b"1234", b"5678", b""], 500, 3),
    ],
)
async def test_providerless_check_only_hashes_bounded_chunks_off_loop(
    monkeypatch, tmp_path, content_length, chunks, expected_status, read_count
):
    class Unavailable(_Controller):
        def plan_file_upload(self, *, source_is_video):
            raise file_transcription_routes.FileProviderUnavailable(ingest=UploadLimit(8, "eight bytes"))

    controller = Unavailable(tmp_path / "files")
    read = AsyncMock(side_effect=chunks)
    loop_thread = threading.get_ident()
    hashed = []
    digest = hashlib.sha256()

    def update(chunk):
        hashed.append((threading.get_ident(), chunk))
        digest.update(chunk)

    monkeypatch.setattr(
        file_transcription_routes,
        "hashlib",
        SimpleNamespace(sha256=lambda: SimpleNamespace(update=update, digest=digest.digest)),
    )

    async def fields():
        yield SimpleNamespace(name="file", filename="same.wav", read_chunk=read)

    request = SimpleNamespace(
        query=MultiDict(duplicates="check"),
        content_type="multipart/form-data",
        content_length=content_length,
        multipart=AsyncMock(return_value=fields()),
        app={
            file_transcription_routes.APP_FILE_TRANSCRIPTION_SERVICE: file_transcription_routes.FileTranscriptionRoutesService(
                controller=controller
            )
        },
    )
    response = await file_transcription_routes.transcribe_file(request)
    assert response.status == expected_status
    assert read.await_count == read_count
    assert all(0 < call.kwargs["size"] <= 1024**2 for call in read.await_args_list)
    assert all(thread != loop_thread for thread, _ in hashed)
    assert not controller.file_upload_root.exists()
    assert not controller.started
    if expected_status == 500:
        assert [chunk for _, chunk in hashed] == [b"1234", b"5678"]
        controller.check_import_duplicate.assert_awaited_once_with(
            ImportSource("file", hashlib.sha256(b"12345678").digest(), check_duplicates=True)
        )
    else:
        controller.check_import_duplicate.assert_not_awaited()
    if expected_status == 413:
        assert "eight bytes" in response.text


@pytest.mark.asyncio
async def test_cancelled_duplicate_waiter_cleans_only_its_upload_without_unlocking_the_owner(tmp_path):
    waiting = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    controller = _Controller(tmp_path / "files")
    service = file_transcription_routes.FileTranscriptionRoutesService(controller=controller)
    lock = ObservedLock()
    service.preparations[hashlib.sha256(b"same").digest()] = lock

    async def fields():
        yield SimpleNamespace(name="file", filename="same.wav", read_chunk=AsyncMock(side_effect=[b"same", b""]))

    request = SimpleNamespace(
        query=MultiDict(duplicates="check"),
        content_type="multipart/form-data",
        content_length=None,
        multipart=AsyncMock(return_value=fields()),
        app={file_transcription_routes.APP_FILE_TRANSCRIPTION_SERVICE: service},
    )
    async with lock, asyncio.timeout(5):
        waiter = asyncio.create_task(file_transcription_routes.transcribe_file(request))
        await waiting.wait()
        assert len(list(controller.file_upload_root.iterdir())) == 1
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert lock.locked()
        assert not list(controller.file_upload_root.iterdir())
    assert controller.started == []
    controller.check_import_duplicate.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_upload_stream_closes_a_file_opened_after_repeated_cancellation(monkeypatch, tmp_path):
    open_started = threading.Event()
    allow_open = threading.Event()

    class TrackedFile:
        closed = False

        def write(self, data: bytes) -> int:
            return len(data)

        def close(self) -> None:
            self.closed = True

    tracked = TrackedFile()

    def delayed_open(*_args, **_kwargs):
        open_started.set()
        assert allow_open.wait(timeout=15.0)
        return tracked

    monkeypatch.setattr(file_transcription_routes, "open", delayed_open, raising=False)
    task = asyncio.create_task(
        file_transcription_routes.write_upload_stream_to_disk(
            _ChunkUploadField([]),
            tmp_path / "upload.bin",
            max_bytes=16,
        )
    )
    assert await asyncio.to_thread(open_started.wait, 5.0)

    task.cancel()
    task.cancel()
    await asyncio.sleep(0)
    completed_before_open = task.done()
    allow_open.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert completed_before_open is False
    assert tracked.closed is True


@pytest.mark.asyncio
async def test_write_upload_stream_never_closes_while_a_canceled_write_is_running(monkeypatch, tmp_path):
    write_started = threading.Event()
    allow_write = threading.Event()

    class TrackedFile:
        closed = False
        close_overlapped_write = False

        def write(self, data: bytes) -> int:
            write_started.set()
            assert allow_write.wait(timeout=15.0)
            return len(data)

        def close(self) -> None:
            self.close_overlapped_write = not allow_write.is_set()
            self.closed = True

    tracked = TrackedFile()
    monkeypatch.setattr(file_transcription_routes, "open", lambda *_args, **_kwargs: tracked, raising=False)
    task = asyncio.create_task(
        file_transcription_routes.write_upload_stream_to_disk(
            _ChunkUploadField([b"abc"]),
            tmp_path / "upload.bin",
            max_bytes=16,
            chunk_size=1,
            write_batch_size=1,
        )
    )
    assert await asyncio.to_thread(write_started.wait, 5.0)

    task.cancel()
    task.cancel()
    await asyncio.sleep(0.05)
    completed_during_write = task.done()
    allow_write.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert completed_during_write is False
    assert tracked.closed is True
    assert tracked.close_overlapped_write is False
