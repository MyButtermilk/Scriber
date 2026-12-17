"""Exercise the actual job source readers without downloading or sending any media."""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import database, web_api
from src.data.job_store import PROVIDER_REQUEST_NOT_STARTED, JobStore, JobType
from src.data.transcript_artifact_store import SourceAssetState
from src.data.transcription_part_store import TranscriptionCheckpointMismatch
from src.web_api import ScriberWebController, TranscriptRecord


@pytest.fixture
def isolated_store(monkeypatch, tmp_path, empty_job_db):
    database._close_all_connections()
    path = tmp_path / "transcripts.db"
    path.write_bytes(empty_job_db)
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DATABASE_PATH", str(path))
    monkeypatch.setenv("SCRIBER_DOWNLOADS_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("SCRIBER_SKIP_LEGACY_DATA_MIGRATION", "1")
    monkeypatch.setattr(database, "_DB_PATH", path)
    store = JobStore(path)
    try:
        yield store
    finally:
        store.close()
        database._close_all_connections()


def _count_source_reads(monkeypatch, path, *, append_during_hash=False):
    """Count bytes returned by both ordinary reads and hashlib.file_digest."""
    original_open = Path.open
    reads = []
    loop_thread = threading.get_ident()

    def open_file(self, mode="r", *args, **kwargs):
        stream = original_open(self, mode, *args, **kwargs)
        if self != path or mode != "rb":
            return stream
        read, readinto = stream.read, stream.readinto

        def record(count):
            assert threading.get_ident() != loop_thread
            if not reads and append_during_hash:
                with original_open(path, "ab") as writer:
                    writer.write(b"changed")
            reads.append(count)

        def count_read(size=-1):
            data = read(size)
            record(len(data))
            return data

        def count_readinto(buffer):
            n = readinto(buffer)
            record(n)
            return n

        stream.read, stream.readinto = count_read, count_readinto
        return stream

    monkeypatch.setattr(Path, "open", open_file)
    return reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("workload", "change"),
    [
        ("file", "none"),
        ("file", "replace"),
        ("file", "setup_error"),
        ("file", "setup_cancelled"),
        ("file", "during_hash"),
        ("file", "during_asset"),
        ("file", "resume_changed"),
        ("youtube", "none"),
        ("youtube", "rewrite"),
        ("youtube", "resume_changed"),
    ],
)
async def test_job_hashes_current_source_once(isolated_store, tmp_path, monkeypatch, request, workload, change):
    store = isolated_store
    controller = ScriberWebController(asyncio.get_running_loop(), job_store=store)
    request.addfinalizer(controller._transcript_artifacts.close)
    workspace = "files" if workload == "file" else "youtube"
    source = tmp_path / "downloads" / workspace / "source-hash" / "source.webm"
    source.parent.mkdir(parents=True, exist_ok=True)
    original = b"a" * (2 * 1024 * 1024 + 71)
    source.write_bytes(original)
    rec = TranscriptRecord(
        id="source-hash",
        title="Source",
        date="Today",
        duration="00:05",
        status="processing",
        type=workload,
        language="en",
        source_url=str(source) if workload == "file" else "https://youtube.com/watch?v=abc123deFGH",
        _youtube_prefer_captions=False,
    )
    job = store.enqueue(transcript_id=rec.id, job_type=JobType(workload), payload={"path": str(source)})
    controller._remember_job_id(rec.id, job.id)
    assert store.mark_running(job.id)
    if change == "resume_changed":
        database.save_transcript(rec)
        route = controller._freeze_background_provider_route(
            workload=workload, provider="openrouter_stt", language="en"
        )
        kind = "uploaded_audio" if workload == "file" else "youtube_audio"
        await controller._register_transcript_source_asset(rec, source, asset_kind=kind)
        checkpoint = await controller._file_transcription_checkpoint(rec, source, route)
        await checkpoint.bind(manifest={"parts": [{"index": 1}]}, request_shape={})
        assert store.mark_failed(job.id, last_error="interrupted")
        assert store.queue_checkpoint_resume(job.id, source_digest=checkpoint.source_digest, expected_attempt=1)
        assert store.mark_running(job.id)
    reads = _count_source_reads(monkeypatch, source, append_during_hash=change == "during_hash")
    pipeline = SimpleNamespace()
    expected = original
    if change == "during_asset":
        add_source_asset = controller._transcript_artifacts.add_source_asset

        def swap_after_registration(**kwargs):
            asset = add_source_asset(**kwargs)
            info = source.stat()
            replacement = source.with_suffix(".new")
            replacement.write_bytes(b"c" * len(original))
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            replacement.replace(source)
            return asset

        monkeypatch.setattr(controller._transcript_artifacts, "add_source_asset", swap_after_registration)

    async def create_pipeline(**_kwargs):
        nonlocal expected
        if change == "setup_error":
            raise RuntimeError("fixture setup failed")
        if change == "setup_cancelled":
            rec.status = "stopped"
            raise asyncio.CancelledError
        if change in {"rewrite", "replace", "resume_changed"}:
            info = source.stat()
            expected = b"b" * len(original)
            target = source.with_suffix(".new") if change == "replace" else source
            target.write_bytes(expected)
            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
            if target != source:
                target.replace(source)
        return pipeline

    async def stop_at_provider(*_args, **_kwargs):
        await pipeline.transcription_checkpoint.bind(manifest={"parts": [{"index": 1}]}, request_shape={})
        raise RuntimeError("fixture reached provider boundary")

    pipeline.transcribe_file_direct = AsyncMock(side_effect=stop_at_provider)
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", lambda _path: 5.0)
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _provider: None)
    monkeypatch.setattr(web_api, "_create_scriber_pipeline_off_loop", create_pipeline)
    monkeypatch.setattr(controller, "_youtube_audio_source", AsyncMock(return_value=source))
    monkeypatch.setattr(controller, "_broadcast_history_updated", AsyncMock())
    monkeypatch.setattr(controller, "_finish_media_job", AsyncMock())
    failed = AsyncMock()
    monkeypatch.setattr(controller, "_fail_media_transcription", failed)
    task = (
        controller._run_file_transcription(rec, source, provider="openrouter_stt")
        if workload == "file"
        else controller._run_youtube_transcription(rec, provider="openrouter_stt")
    )
    if change == "setup_cancelled":
        with pytest.raises(asyncio.CancelledError):
            await task
        if workload == "file":
            assert await controller._cleanup_owned_file_source(source, reason="stopped", transcript_id=rec.id)
        assert not source.exists()
        failed.assert_not_awaited()
        pipeline.transcribe_file_direct.assert_not_awaited()
        (asset,) = controller._transcript_artifacts.list_source_assets(rec.id)
        assert asset.state == SourceAssetState.PURGED
        assert asset.sha256 == hashlib.sha256(original).hexdigest()
        assert sum(reads) == len(original)
    else:
        await task

    await controller._wait_for_detached_tasks()
    if change == "setup_cancelled":
        return
    failed.assert_awaited_once()
    error = failed.await_args.args[1]
    if change in {"during_hash", "during_asset"}:
        assert "source changed" in str(error)
        pipeline.transcribe_file_direct.assert_not_awaited()
        assert not store.has_transcription_checkpoint(job.id)
        assert store.get(job.id).provider_request_state == PROVIDER_REQUEST_NOT_STARTED
        return
    if change == "resume_changed":
        assert isinstance(error, TranscriptionCheckpointMismatch)
        assert pipeline.transcription_checkpoint.source_digest == hashlib.sha256(expected).hexdigest()
    elif change == "setup_error":
        assert str(error) == "fixture setup failed"
        pipeline.transcribe_file_direct.assert_not_awaited()
    else:
        assert str(error) == "fixture reached provider boundary"
        assert pipeline.transcription_checkpoint.source_digest == hashlib.sha256(expected).hexdigest()
        assert store.checkpoint_source_path(job.id) == source.resolve()
    (asset,) = controller._transcript_artifacts.list_source_assets(rec.id)
    assert asset.byte_count == len(expected)
    assert asset.sha256 == hashlib.sha256(original if change == "resume_changed" else expected).hexdigest()
    assert sum(reads) == len(expected)
    assert max(reads) <= 1024 * 1024
