"""Real HTTP admission and SQLite persistence with synthetic media and no external providers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from loguru import logger

from src import database, web_api
from src.api import file_transcription_routes as files, upload_policy
from src.api.operation_diagnostics import operation_diagnostics_middleware
from src.api.transcript_routes import register_transcript_routes
from src.api.youtube_routes import register_youtube_routes
from src.core import logging_setup
from src.data.import_identity import DuplicateCheckUnavailable, DuplicateImport, ImportSource
from src.data.job_store import JobStore
from src.youtube_download import YouTubeCaptionCue, YouTubeTranscript

_VIDEO = "Ab12_-Cd345"
_URL = f"https://www.youtube.com/watch?v={_VIDEO}"
_FILE = "/api/file/transcribe"
_YOUTUBE = "/api/youtube/transcribe"
_CHECK = "?duplicates=check"
_ALLOW = "?duplicates=allow"
_MEDIA = b"\x00\x01private-original-video\xff\xfe" * 17
_DIGEST = hashlib.sha256(_MEDIA).digest()


@pytest.fixture
def backend(tmp_path, monkeypatch):
    database._close_all_connections()
    path = tmp_path / "transcripts.db"
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DATABASE_PATH", str(path))
    monkeypatch.setenv("SCRIBER_DOWNLOADS_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("SCRIBER_SKIP_LEGACY_DATA_MIGRATION", "1")
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(database, "_DB_PATH", path)
    monkeypatch.setattr(web_api, "_validate_provider_ready", lambda _: None)
    monkeypatch.setattr(web_api, "_probe_media_duration_seconds", Mock(return_value=65.0))
    monkeypatch.setattr(web_api.Config, "AUTO_SUMMARIZE", False)
    monkeypatch.setattr(web_api.ScriberWebController, "_select_available_provider", lambda _: "assemblyai")
    monkeypatch.setattr(web_api.ScriberWebController, "_provider_candidates", lambda _: ["assemblyai"])

    @asynccontextmanager
    async def open_backend(*, run_jobs=False):
        controller = web_api.ScriberWebController(asyncio.get_running_loop(), job_store=JobStore(path))
        if not run_jobs:
            controller._schedule_file_job = Mock()
            controller._schedule_youtube_job = Mock()
        controller._broadcast_history_updated = AsyncMock()
        controller._request_soniox_cleanup = AsyncMock()
        app = web.Application(
            middlewares=[web_api.cors_middleware, web_api.session_token_middleware, operation_diagnostics_middleware]
        )
        files.register_file_transcription_routes(app, controller=controller)
        register_youtube_routes(app, controller=controller)
        register_transcript_routes(app, controller=controller, renderer=Mock())
        try:
            async with TestClient(TestServer(app)) as client:
                yield client, controller
        finally:
            if run_jobs:
                await controller.drain_background_tasks_for_shutdown(timeout_seconds=2.0)
            controller.shutdown()
            controller.close_persistence_stores()

    try:
        yield open_backend
    finally:
        database._close_all_connections()


@pytest.fixture
def diagnostics(monkeypatch):
    monkeypatch.setattr(logging_setup, "_LOGGING_ENABLED", True)
    logs: list[str] = []
    sink = logger.add(lambda message: logs.append(str(message)), serialize=True)
    try:
        yield logs
    finally:
        logger.remove(sink)


def _upload(client, name="recording.wav", body=_MEDIA, query=_CHECK, **kwargs):
    form = FormData()
    form.add_field("file", body, filename=name, content_type="application/octet-stream")
    return client.post(_FILE + query, data=form, **kwargs)


def _video(client, url=_URL, query=_CHECK, **metadata):
    return client.post(_YOUTUBE + query, json={"url": url, **metadata})


async def _match(response, *, kind, status, expected_id):
    assert response.status == 409, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    data = await response.json()
    assert set(data) == {"duplicate"}
    match = data["duplicate"]
    assert set(match) == {"id", "type", "status", "title", "date", "duration"}
    assert all(isinstance(value, str) for value in match.values())
    assert (match["id"], match["type"], match["status"]) == (expected_id, kind, status)
    return match


def _complete(controller, transcript_id):
    rec = controller._get_history_record(transcript_id)
    rec.status = "completed"
    rec.step = "Completed"
    rec.content = "private-transcript-text"
    rec.summary = "private-summary"
    assert database.save_transcript_terminal_transition(rec)
    assert controller._job_store.mark_completed(rec.id)
    return rec


async def _extract(_path: Path, root: Path) -> Path:
    # Distinct uploads can produce identical provider inputs.
    output = root / "prepared.webm"
    output.write_bytes(b"identical-prepared-audio")
    return output


@pytest.mark.asyncio
async def test_real_queue_and_canonical_commits_do_not_lose_keys_or_repeat_provider_work(backend, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    def fake_pipeline(*, on_transcription, **_kwargs):
        async def transcribe_file(_path):
            entered.set()
            await release.wait()
            on_transcription("Synthetic file speech.", True)

        return SimpleNamespace(transcribe_file=transcribe_file, last_structured_transcript_payload=None)

    pipeline = AsyncMock(side_effect=fake_pipeline)
    captions = AsyncMock(
        return_value=YouTubeTranscript(
            text="Timed caption.",
            language="en",
            is_automatic=False,
            duration_seconds=10.0,
            cues=(YouTubeCaptionCue(start_ms=0, end_ms=1000, text="Timed caption."),),
        )
    )
    audio = AsyncMock(side_effect=AssertionError("unexpected audio download"))
    monkeypatch.setattr(web_api, "_create_scriber_pipeline_off_loop", pipeline)
    monkeypatch.setattr(web_api, "supports_direct_file_upload", lambda _: False)
    monkeypatch.setattr(web_api, "download_youtube_transcript", captions)
    monkeypatch.setattr(web_api, "download_youtube_audio", audio)
    async with backend(run_jobs=True) as (client, ctl), asyncio.timeout(30):
        ctl._apply_speaker_diarization_fallback = AsyncMock(return_value=[])
        file_id = (await (await _upload(client)).json())["id"]
        try:
            await entered.wait()
            await _match(await _upload(client, "renamed.wav"), kind="file", status="processing", expected_id=file_id)
        finally:
            release.set()
        video_id = (await (await _video(client, preferCaptions=True)).json())["id"]
        await asyncio.gather(*ctl._running_tasks.values())
        assert database.get_transcript(file_id)["content"] == "[0:00] Synthetic file speech."
        assert database.get_transcript(video_id)["content"] == "[0:00] Timed caption."
        assert not list(ctl.file_upload_root.iterdir())
        assert not ctl._job_store.list_pending()
        await _match(await _upload(client), kind="file", status="completed", expected_id=file_id)
        await _match(
            await _video(client, preferCaptions=False), kind="youtube", status="completed", expected_id=video_id
        )
        assert not ctl._running_tasks
        pipeline.assert_awaited_once()
        captions.assert_awaited_once()
        audio.assert_not_awaited()


@pytest.mark.asyncio
async def test_original_video_bytes_survive_purge_restart_and_rename_without_repreparing(
    backend, diagnostics, monkeypatch
):
    extract = AsyncMock(side_effect=_extract)
    monkeypatch.setattr(files, "extract_audio_from_video", extract)
    async with backend() as (client, ctl):
        response = await _upload(client, "original.mp4", query="")
        assert response.status == 200
        record = await response.json()
        original = _complete(ctl, record["id"])
        assert await ctl._cleanup_owned_file_source(original.source_url, reason="completed")
        assert not list(ctl.file_upload_root.iterdir())
        assert (
            database._get_connection()
            .execute("SELECT import_key FROM transcripts WHERE id = ?", (original.id,))
            .fetchone()[0]
            == _DIGEST
        )
        for projection in (
            record,
            database.get_transcript(original.id),
            database.load_transcript_metadata_page(),
            database.search_transcript_metadata("original"),
            ctl._job_store.get(original.id).payload,
        ):
            assert _DIGEST.hex() not in json.dumps(projection)
            assert "import_key" not in projection

    async with backend() as (client, ctl):
        assert not ctl._history
        response = await _upload(client, "private-renamed.mov")
        found = await _match(response, kind="file", status="completed", expected_id=original.id)
        assert (found["title"], found["duration"]) == ("original.mp4", "01:05")
        assert response.headers["X-Scriber-Correlation-Id"] != original.id
        assert not list(ctl.file_upload_root.iterdir())
        assert not ctl._history
        ctl._schedule_file_job.assert_not_called()
        ctl._broadcast_history_updated.assert_not_awaited()
        assert not ctl._job_store.list_pending()
        extract.assert_awaited_once()
        web_api._probe_media_duration_seconds.assert_called_once()
        assert (await _upload(client, "original.mp4", _MEDIA[:-1] + b"!")).status == 200
        repeated = await _upload(client, "again.mp4", query=_ALLOW)
        assert repeated.status == 200 and (await repeated.json())["id"] != original.id
        assert len(ctl._job_store.list_pending()) == 2
        # A newer pending duplicate must not obscure the already readable text.
        await _match(await _upload(client, "new.mov"), kind="file", status="completed", expected_id=original.id)
        assert extract.await_count == 3
        assert len(list(ctl.file_upload_root.iterdir())) == 2
        assert (await client.delete(f"/api/transcripts/{original.id}")).status == 200
        assert database.get_transcript(original.id) is None
        await _match(
            await _upload(client),
            kind="file",
            status="processing",
            expected_id=(await repeated.json())["id"],
        )
    for private in (
        _DIGEST.hex(),
        "private-original-video",
        "private-transcript-text",
        "private-summary",
        "private-renamed",
    ):
        assert private not in "".join(diagnostics)
        assert private not in json.dumps(found)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename, provider", [("renamed.wav", "assemblyai"), ("renamed.mp4", None), ("renamed.mp3", "onnx_local")]
)
async def test_checked_files_can_find_existing_text_without_an_available_provider(
    backend, monkeypatch, diagnostics, filename, provider
):
    async with backend() as (client, ctl):
        first = await _upload(client)
        assert first.status == 200
        original = _complete(ctl, (await first.json())["id"])
        assert await ctl._cleanup_owned_file_source(original.source_url, reason="completed")
        unavailable = RuntimeError("private-provider-details")
        select = Mock(return_value=provider, side_effect=None if provider else unavailable)
        monkeypatch.setattr(ctl, "_select_available_provider", select)
        monkeypatch.setattr(web_api, "_validate_provider_ready", Mock(side_effect=unavailable))
        monkeypatch.setattr(ctl, "_freeze_background_provider_route", Mock(side_effect=AssertionError("route")))
        monkeypatch.setattr(files, "write_upload_stream_to_disk", AsyncMock(side_effect=AssertionError("disk")))
        monkeypatch.setattr(files, "extract_audio_from_video", AsyncMock(side_effect=AssertionError("ffmpeg")))
        check = AsyncMock(wraps=ctl.check_import_duplicate)
        monkeypatch.setattr(ctl, "check_import_duplicate", check)

        match = await _upload(client, filename)
        await _match(match, kind="file", status="completed", expected_id=original.id)
        assert match.headers["X-Scriber-Correlation-Id"] != original.id
        for query, body in ((_CHECK, b"different"), (_ALLOW, _MEDIA), ("", _MEDIA)):
            response = await _upload(client, filename, body, query=query)
            assert response.status == 500
            assert await response.json() == {
                "code": "file_provider_unavailable",
                "message": "Failed to process file upload",
                "correlationId": response.headers["X-Scriber-Correlation-Id"],
            }
        assert "private-provider-details" not in "".join(diagnostics)
        assert select.call_count == 4
        assert check.await_count == 2
        ctl._freeze_background_provider_route.assert_not_called()
        files.write_upload_stream_to_disk.assert_not_awaited()
        files.extract_audio_from_video.assert_not_awaited()
        ctl._schedule_file_job.assert_called_once()
        web_api._probe_media_duration_seconds.assert_called_once()
        assert not list(ctl.file_upload_root.iterdir())
        assert not ctl._job_store.list_pending()
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "youtube"])
async def test_missing_cohere_rejects_only_new_audio_work_before_admission(backend, monkeypatch, kind):
    from src import cohere_model, onnx_stt
    from src.web_api_helpers import _validate_provider_ready

    async with backend() as (client, ctl):
        submit = _upload if kind == "file" else _video
        monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "onnx_local")
        monkeypatch.setattr(web_api.Config, "ONNX_MODEL", cohere_model.MODEL_ID)
        monkeypatch.setattr(web_api.Config, "YOUTUBE_PREFER_CAPTIONS", False)
        monkeypatch.setattr(ctl, "_select_available_provider", ctl._provider_router.select)
        monkeypatch.setattr(ctl, "_provider_candidates", ctl._provider_router.candidates)
        monkeypatch.setattr(web_api, "_validate_provider_ready", _validate_provider_ready)
        monkeypatch.setattr(onnx_stt, "is_onnx_available", lambda: True)
        monkeypatch.setattr(onnx_stt, "is_model_downloaded", lambda model: False)

        for query in (_CHECK, _ALLOW, ""):
            response = await submit(client, query=query)
            assert response.status == 400
            expected = {"code": "onnx_model_missing", "message": cohere_model.MISSING_ERROR}
            if kind == "file":
                expected["correlationId"] = response.headers["X-Scriber-Correlation-Id"]
            assert await response.json() == expected

        # A missing runtime cannot be fixed by downloading the model.
        with monkeypatch.context() as no_runtime:
            no_runtime.setattr(onnx_stt, "is_onnx_available", lambda: False)
            response = await submit(client)
            assert response.status == 500
            assert (await response.json()).get("code") == ("file_provider_unavailable" if kind == "file" else None)

        ctl._schedule_file_job.assert_not_called()
        ctl._schedule_youtube_job.assert_not_called()
        web_api._probe_media_duration_seconds.assert_not_called()
        assert not ctl._job_store.list_pending()
        assert not ctl.file_upload_root.exists() or not list(ctl.file_upload_root.iterdir())
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 0

        if kind == "youtube":
            # Captions may succeed without a local recognizer.
            first = await _video(client, preferCaptions=True)
        else:
            with monkeypatch.context() as installed:
                installed.setattr(onnx_stt, "is_model_downloaded", lambda model: True)
                first = await _upload(client)
        assert first.status == 200
        original = _complete(ctl, (await first.json())["id"])
        await _match(await submit(client), kind=kind, status="completed", expected_id=original.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, ceiling", [("assemblyai", 8), (None, 4)])
async def test_providerless_check_keeps_selected_or_default_raw_audio_limit(backend, monkeypatch, provider, ceiling):
    async with backend() as (client, ctl):
        # Exercise the production policy at a small scale, with no disk writes.
        monkeypatch.delenv("SCRIBER_UPLOAD_MAX_BYTES", raising=False)
        monkeypatch.delenv("SCRIBER_UPLOAD_MAX_MB", raising=False)
        monkeypatch.setattr(upload_policy, "_DEFAULT_AUDIO_INGEST_MAX_BYTES", 4)
        monkeypatch.setitem(upload_policy._PROVIDER_AUDIO_UPLOAD_LIMITS, "assemblyai", (8, "eight bytes"))
        unavailable = RuntimeError("unavailable")
        select = Mock(return_value=provider, side_effect=None if provider else unavailable)
        monkeypatch.setattr(ctl, "_select_available_provider", select)
        monkeypatch.setattr(web_api, "_validate_provider_ready", Mock(side_effect=unavailable))
        check = AsyncMock(side_effect=DuplicateCheckUnavailable())
        monkeypatch.setattr(ctl, "check_import_duplicate", check)
        assert (await _upload(client, body=b"x" * (ceiling + 1))).status == 413
        check.assert_not_awaited()
        response = await _upload(client, body=b"x" * ceiling)
        assert response.status == 503
        assert (await response.json())["code"] == "duplicate_check_unavailable"
        check.assert_awaited_once()
        ctl._schedule_file_job.assert_not_called()
        assert not ctl._job_store.list_pending()


@pytest.mark.asyncio
async def test_checked_miss_keeps_the_only_provider_plan_frozen_before_streaming(backend, monkeypatch):
    async with backend() as (client, ctl):
        select = Mock(side_effect=["assemblyai", "smallest"])
        validate = Mock()
        freeze = Mock(wraps=ctl._freeze_background_provider_route)
        monkeypatch.setattr(ctl, "_select_available_provider", select)
        monkeypatch.setattr(web_api, "_validate_provider_ready", validate)
        monkeypatch.setattr(ctl, "_freeze_background_provider_route", freeze)
        monkeypatch.setenv("SCRIBER_UPLOAD_MAX_BYTES", "8192")
        stream = files.write_upload_stream_to_disk

        async def change_policy_while_streaming(*args, **kwargs):
            select.assert_called_once_with()
            validate.assert_called_once_with("assemblyai")
            assert freeze.call_count == 1
            monkeypatch.setenv("SCRIBER_UPLOAD_MAX_BYTES", "1")
            return await stream(*args, **kwargs)

        monkeypatch.setattr(files, "write_upload_stream_to_disk", change_policy_while_streaming)
        response = await _upload(client)
        assert response.status == 200
        job = ctl._job_store.get((await response.json())["id"])
        assert job.payload["executionRoute"]["provider"] == "assemblyai"
        assert job.payload["fileUploadPlan"]["provider"] == "assemblyai"
        assert job.payload["fileUploadPlan"]["finalAudioMaxBytes"] == 8192
        assert select.call_count == freeze.call_count == 1


@pytest.mark.asyncio
async def test_checked_files_still_fail_closed_on_unrelated_planning_errors(backend, monkeypatch):
    async with backend() as (client, ctl):
        first = await _upload(client)
        assert first.status == 200
        _complete(ctl, (await first.json())["id"])
        monkeypatch.setattr(ctl, "_freeze_background_provider_route", Mock(side_effect=RuntimeError("route failed")))
        monkeypatch.setattr(ctl, "check_import_duplicate", AsyncMock())
        monkeypatch.setattr(files, "write_upload_stream_to_disk", AsyncMock(side_effect=AssertionError("disk")))
        assert (await _upload(client)).status == 500
        ctl.check_import_duplicate.assert_not_awaited()
        files.write_upload_stream_to_disk.assert_not_awaited()
        ctl._schedule_file_job.assert_called_once()


@pytest.mark.asyncio
async def test_youtube_aliases_check_before_provider_planning_and_allow_a_new_job(backend, monkeypatch, diagnostics):
    async with backend() as (client, ctl):
        first = await _video(client, query="", title="First video", duration="12:34", duplicates="check")
        assert first.status == 200
        transcript_id = (await first.json())["id"]
        row = _complete(ctl, transcript_id)
        # The preflight must not require a ready fallback provider.
        with monkeypatch.context() as blocked:
            blocked.setattr(ctl, "_provider_candidates", Mock(side_effect=AssertionError("provider planning")))
            for url in (
                f"https://youtu.be/{_VIDEO}?si=private-token&t=30",
                f"https://m.youtube.com/shorts/{_VIDEO}?feature=share",
                f"https://www.youtube-nocookie.com/embed/{_VIDEO}#t=15",
                f"https://youtube.com/live/{_VIDEO}?v=Other_ID123",
                f"https://www.youtube.com/watch?list=xyz&v={_VIDEO}&t=20s",
            ):
                response = await _video(client, url, duplicates="allow", preferCaptions=False)
                found = await _match(response, kind="youtube", status="completed", expected_id=row.id)
                assert (found["title"], found["duration"]) == ("First video", "12:34")
            ctl._provider_candidates.assert_not_called()
        ctl._schedule_youtube_job.assert_called_once()
        assert (await _video(client, query=_ALLOW)).status == 200
        assert (await _video(client, query="", duplicates="check")).status == 200
        assert (await _video(client, _URL.replace(_VIDEO, _VIDEO.lower()))).status == 200
        assert ctl._schedule_youtube_job.call_count == 4
        assert len(ctl._job_store.list_pending()) == 3
    for private in (_VIDEO, "private-token", "private-transcript-text", "private-summary", "https://"):
        assert private not in json.dumps(found)
        assert private not in "".join(diagnostics)


@pytest.mark.asyncio
async def test_migration_indexes_proven_legacy_video_ids_only_and_deletion_releases_identity(backend):
    with database._get_connection() as conn:
        conn.execute("""
            CREATE TABLE transcripts (
                id TEXT PRIMARY KEY, title TEXT, date TEXT, duration TEXT, status TEXT, type TEXT,
                language TEXT, step TEXT, source_url TEXT, channel TEXT, thumbnail_url TEXT,
                content TEXT, created_at TEXT, updated_at TEXT, summary TEXT
            )
        """)
        conn.executemany(
            """INSERT INTO transcripts VALUES (
                ?, ?, 'Yesterday', '05:40', 'completed', ?, 'en', 'Completed', ?, '', '',
                'private-transcript-text', '2020-03-05T09:10:00', '2020-03-05T09:11:00', ''
            )""",
            (
                ("old-file", "recording.wav", "file", r"C:\private\recording.wav"),
                ("old-video", "Recovered title", "youtube", f"https://youtu.be/{_VIDEO}?t=90"),
                ("not-a-video", "Same title", "youtube", f"https://example.test/?v={_VIDEO}"),
                ("ambiguous", "Same title", "youtube", f"{_URL}&v={_VIDEO}"),
            ),
        )

    async with backend() as (client, ctl):
        found = await _match(await _video(client), kind="youtube", status="completed", expected_id="old-video")
        assert found["date"] == "2020-03-05"
        assert found["title"] == "Recovered title"
        assert (await _upload(client)).status == 200
        assert (await client.delete("/api/transcripts/old-video")).status == 200
        assert (await _video(client)).status == 200
        assert len(ctl._job_store.list_pending()) == 2
        assert database.get_transcript("old-file")["content"] == "private-transcript-text"
        assert database.search_transcript_metadata("Recovered")["total"] == 0


@pytest.mark.asyncio
async def test_skip_failed_stopped_deleting_and_empty_matches_and_select_newest_real_text(backend):
    async with backend() as (client, ctl):
        for index, (status, step, content) in enumerate(
            (
                ("completed", "Completed", "first"),
                ("completed", "Completed", "second"),
                ("processing", "Queued", ""),
                ("completed", "Completed", "  \r\n\t"),
                ("completed", "Deleting", "deleted text"),
                ("failed", "Failed", "legacy failure"),
                ("stopped", "Stopped", "canceled text"),
                ("processing", "Stopping...", ""),
                ("processing", "Cancellation pending", ""),
            )
        ):
            database.save_transcript(
                {
                    "id": f"entry-{index}",
                    "type": "youtube",
                    "title": f"item {index}",
                    "duration": "01:40",
                    "sourceUrl": _URL,
                    "status": status,
                    "step": step,
                    "content": content,
                    "createdAt": f"2025-01-0{index + 1}T12:30:00",
                }
            )
        ctl._job_store.enqueue(transcript_id="entry-2", job_type="youtube", job_id="entry-2")
        for index, status in ((1, "completed"), (0, "completed"), (2, "processing")):
            await _match(await _video(client), kind="youtube", status=status, expected_id=f"entry-{index}")
            assert database.delete_transcript(f"entry-{index}")
        assert (await _video(client)).status == 200
        ctl._schedule_youtube_job.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("admission", [False, True])
async def test_returning_first_match_releases_snapshot_before_the_next_write(backend, admission):
    async with backend():
        source = ImportSource("youtube", _VIDEO.encode("ascii"), check_duplicates=True)
        video = {"type": "youtube", "sourceUrl": _URL, "title": "Video", "content": "Ready", "status": "completed"}
        database.save_transcript({**video, "id": "older"})
        database.save_transcript({**video, "id": "newer"})
        with pytest.raises(DuplicateImport) as match:
            if admission:
                database.save_transcript({**video, "id": "copy"}, import_source=source)
            else:
                database.check_import_duplicate(source)

        # The HTTP task may still hold the exception while other workers
        # commit. The original worker must be able to write fresh data.
        await asyncio.to_thread(database.save_transcript, {**video, "id": "different", "type": "file"})
        database.save_transcript({**video, "id": "after", "type": "file"})
        assert database.get_transcript("different")["content"] == "Ready"
        assert match.value.metadata["id"] in {"older", "newer"}


@pytest.mark.asyncio
async def test_concurrent_file_preparations_only_serialize_identical_input(backend, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    prepared = []

    async def gated_extract(path, root):
        prepared.append(path.name)
        if path.name == "first.mp4":
            started.set()
            await release.wait()
        return await _extract(path, root)

    monkeypatch.setattr(files, "extract_audio_from_video", gated_extract)
    async with backend() as (client, ctl), asyncio.timeout(10):
        first = asyncio.create_task(_upload(client, "first.mp4"))
        await started.wait()
        second = asyncio.create_task(_upload(client, "renamed.mp4"))
        try:
            other = await _upload(client, "other.mp4", _MEDIA + b"!")
            assert other.status == 200
            assert not second.done()
        finally:
            release.set()
        admitted, rejected = await asyncio.gather(first, second)
        assert admitted.status == 200
        await _match(rejected, kind="file", status="processing", expected_id=(await admitted.json())["id"])
        assert prepared == ["first.mp4", "other.mp4"]
        assert len(ctl._job_store.list_pending()) == 2
        assert ctl._schedule_file_job.call_count == 2
        assert len(list(ctl.file_upload_root.iterdir())) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "youtube"])
async def test_two_controllers_both_miss_preflight_but_only_one_can_admit(backend, kind, monkeypatch):
    # Separate HTTP apps, lock registries and resume lanes share one durable DB.
    # Force both through the preflight miss before allowing either parent insert.
    both_checked = asyncio.Barrier(2)
    check = web_api.ScriberWebController.check_import_duplicate

    async def race(controller, source: ImportSource):
        await check(controller, source)
        await both_checked.wait()

    monkeypatch.setattr(web_api.ScriberWebController, "check_import_duplicate", race)
    async with backend() as (a, first), backend() as (b, second), asyncio.timeout(10):
        submit = _upload if kind == "file" else _video
        responses = await asyncio.gather(submit(a), submit(b))
        winner, loser = sorted(responses, key=lambda response: response.status)
        assert winner.status == 200
        admitted_id = (await winner.json())["id"]
        await _match(loser, kind=kind, status="processing", expected_id=admitted_id)
        assert [job.id for job in first._job_store.list_pending()] == [admitted_id]
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 1
        assert len(first._history) + len(second._history) == 1
        assert (
            sum(ctl._schedule_file_job.call_count + ctl._schedule_youtube_job.call_count for ctl in (first, second))
            == 1
        )
        if kind == "file":
            assert [path.name for path in first.file_upload_root.iterdir()] == [admitted_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize("failure_on", [1, 2], ids=["preflight", "parent-transaction"])
async def test_unavailable_lookup_fails_closed_and_redacts_errors(backend, monkeypatch, diagnostics, kind, failure_on):
    original = database._check_import_duplicate
    loop_thread = threading.get_ident()
    calls = 0

    def broken_lookup(*args, **kwargs):
        nonlocal calls
        assert threading.get_ident() != loop_thread
        calls += 1
        if calls == failure_on:
            raise sqlite3.OperationalError(f"private-exception {_DIGEST.hex()} {_URL} C:/private/source")
        return original(*args, **kwargs)

    monkeypatch.setattr(database, "_check_import_duplicate", broken_lookup)
    async with backend() as (client, ctl):
        submit = _upload if kind == "file" else _video
        response = await submit(client)
        assert response.status == 503
        assert (await response.json())["code"] == "duplicate_check_unavailable"
        assert response.headers["Cache-Control"] == "no-store"
        assert calls == failure_on
        assert not ctl._history
        assert not ctl._job_store.list_pending()
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 0
        ctl._schedule_file_job.assert_not_called()
        ctl._schedule_youtube_job.assert_not_called()
        if kind == "file":
            assert not list(ctl.file_upload_root.iterdir())
        if failure_on == 1:
            web_api._probe_media_duration_seconds.assert_not_called()
        for private in ("private-exception", _DIGEST.hex(), _VIDEO, "C:/private/source"):
            assert private not in await response.text()
            assert private not in "".join(diagnostics)
        # A failed check is not a permanent reservation or an implicit retry.
        assert (await submit(client)).status == 200
        assert len(ctl._job_store.list_pending()) == 1


@pytest.mark.asyncio
async def test_authentication_and_explicit_query_policy_precede_admission(backend, monkeypatch):
    async with backend() as (client, ctl):
        monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "test-token")
        for endpoint in (_FILE, _YOUTUBE):
            denied = await client.post(endpoint + _CHECK)
            assert denied.status == 401
            blocked = await client.post(
                endpoint + _CHECK, headers={"X-Scriber-Token": "test-token", "Origin": "https://example.test"}
            )
            assert blocked.status == 403
        monkeypatch.delenv("SCRIBER_SESSION_TOKEN")
        for query in ("?duplicates=", "?duplicates=unexpected", "?duplicates=allow&duplicates=check"):
            assert (await _upload(client, query=query)).status == 400
            assert (await _video(client, query=query)).status == 400
        for url in (
            f"{_URL}&v={_VIDEO}",
            f"https://example.test/?v={_VIDEO}",
            f"https://youtube.com/watch?next={_URL}",
            "https://youtube.com/channel/abc",
        ):
            assert (await _video(client, url)).status == 400
        assert not ctl.file_upload_root.exists()
        assert not ctl._job_store.list_pending()
        ctl._schedule_file_job.assert_not_called()
        ctl._schedule_youtube_job.assert_not_called()
        # Older callers have always been able to submit a YouTube URL without
        # a provable video identity. Only the opt-in check needs one.
        assert (await _video(client, "https://youtu.be/abc", query="")).status == 200


@pytest.mark.asyncio
async def test_legacy_client_metadata_cannot_smuggle_paths_hashes_or_urls_into_the_match(backend, diagnostics):
    async with backend() as (client, ctl):
        for index, title in enumerate((r"C:\private\title", f"video {_URL}", _DIGEST.hex(), "dir/secret/audio.wav")):
            row_id = f"old-{index}"
            database.save_transcript(
                {
                    "id": row_id,
                    "type": "youtube",
                    "title": title,
                    "duration": "https://private",
                    "date": "C:/private",
                    "sourceUrl": _URL,
                    "status": "completed",
                    "content": "private text",
                }
            )
            match = await _match(await _video(client), kind="youtube", status="completed", expected_id=row_id)
            assert match["title"] == "YouTube"
            assert match["duration"] == "--:--"
            assert "private" not in json.dumps(match)
            assert title not in "".join(diagnostics)
            assert database.delete_transcript(row_id)
        ctl._schedule_youtube_job.assert_not_called()


@pytest.mark.asyncio
async def test_enqueuing_failure_releases_the_key_and_unowned_workspace(backend, monkeypatch):
    async with backend() as (client, ctl):
        with monkeypatch.context() as failed:
            failed.setattr(ctl._job_store, "enqueue", Mock(side_effect=OSError("private-enqueue-failure")))
            rejected = await _upload(client)
            assert rejected.status == 500
            assert "private-enqueue-failure" not in await rejected.text()
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 0
        assert not list(ctl.file_upload_root.iterdir())
        assert not ctl._job_store.list_pending()
        ctl._schedule_file_job.assert_not_called()
        accepted = await _upload(client)
        assert accepted.status == 200
        assert len(ctl._job_store.list_pending()) == 1
        ctl._schedule_file_job.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("submit", [_upload, _video])
@pytest.mark.parametrize("raises", [False, True])
async def test_failed_rollback_is_reconciled_without_restart(backend, monkeypatch, submit, raises):
    async with backend() as (client, ctl):
        with monkeypatch.context() as failed:
            failed.setattr(ctl._job_store, "enqueue", Mock(side_effect=OSError("queue unavailable")))
            delete = Mock(side_effect=OSError("busy")) if raises else Mock(return_value=False)
            failed.setattr(database, "delete_transcript", delete)
            assert (await submit(client)).status == 500
        assert not ctl._job_store.list_pending()
        (orphan,) = database.load_transcript_metadata_page(include_incomplete=True)["items"]
        assert ctl._retry_scheduler.due_monotonic is not None
        with monkeypatch.context() as unreadable:
            unreadable.setattr(ctl._job_store, "get_by_transcript_id", Mock(side_effect=OSError("busy")))
            await ctl.resume_pending_jobs()
        assert database.transcript_exists_or_raise(orphan["id"])
        await ctl.resume_pending_jobs()
        assert not database.transcript_exists_or_raise(orphan["id"])
        assert (await submit(client)).status == 200
        assert len(ctl._job_store.list_pending()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("submit", [_upload, _video])
async def test_lost_parent_write_response_is_rolled_back_before_enqueue(backend, monkeypatch, submit):
    async with backend() as (client, ctl):
        save = database.save_transcript

        def commit_then_fail(*args, **kwargs):
            save(*args, **kwargs)
            raise OSError("acknowledgement lost")

        with monkeypatch.context() as failed:
            failed.setattr(database, "save_transcript", commit_then_fail)
            failed.setattr(web_api, "_TRANSCRIPT_PERSIST_RETRY_DELAYS", (0,))
            assert (await submit(client)).status == 500
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 0
        assert not ctl._job_store.list_pending()
        assert (await submit(client)).status == 200


@pytest.mark.asyncio
async def test_deferred_rollback_keeps_a_job_found_at_reconciliation(backend, monkeypatch):
    async with backend() as (client, ctl):
        with monkeypatch.context() as failed:
            failed.setattr(ctl._job_store, "enqueue", Mock(side_effect=OSError("queue unavailable")))
            failed.setattr(database, "delete_transcript", Mock(return_value=False))
            assert (await _video(client)).status == 500
        (orphan,) = database.load_transcript_metadata_page(include_incomplete=True)["items"]
        key = orphan["id"]
        assert key in ctl._startup_orphan_admissions
        ctl._job_store.enqueue(transcript_id=key, job_type="youtube", job_id=key, payload={"url": _URL})
        await ctl._sweep_startup_background_admission_orphans(discover=False)
        assert key not in ctl._startup_orphan_admissions
        assert database.transcript_exists_or_raise(key)
        assert (await _video(client)).status == 409
        assert len(ctl._job_store.list_pending()) == 1


@pytest.mark.asyncio
async def test_terminal_failure_or_cancel_before_parent_projection_is_not_offered(backend):
    async with backend() as (client, ctl):
        first = await _video(client)
        first_id = (await first.json())["id"]
        assert ctl._job_store.mark_failed(first_id, last_error="failed")
        # This crash window leaves the parent marked as processing until recovery.
        assert database.get_transcript_state(first_id) == ("youtube", "processing")
        second = await _video(client)
        assert second.status == 200
        assert ctl._job_store.mark_canceled((await second.json())["id"])
        third = await _video(client)
        assert third.status == 200
        await _match(await _video(client), kind="youtube", status="processing", expected_id=(await third.json())["id"])
        assert ctl._schedule_youtube_job.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "youtube"])
@pytest.mark.parametrize(
    "parent_status, running, miss_preflight",
    [("failed", False, False), ("stopped", True, False), ("failed", True, True)],
)
async def test_active_checkpoint_resume_blocks_a_second_import_before_parent_save(
    backend, tmp_path, kind, parent_status, running, miss_preflight
):
    async with backend() as (client, ctl):
        submit = _upload if kind == "file" else _video
        first = await submit(client)
        assert first.status == 200
        parent_id = (await first.json())["id"]
        record = ctl._get_history_record(parent_id)
        store = ctl._job_store
        job = store.get_by_transcript_id(parent_id)
        assert store.mark_running(job.id)
        source = tmp_path / "prepared.mp3"
        source.write_bytes(b"prepared audio")
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        checkpoint = store.transcription_checkpoint(
            job.id, source_digest=digest, source_path=source, execution_route={"provider": "azure_mai"}
        )
        await checkpoint.bind(manifest={"parts": [{"index": 1}, {"index": 2}]}, request_shape={})
        await checkpoint.mark_started(1)
        await checkpoint.save_success(1, {"text": "paid part"})
        if parent_status == "failed":
            assert store.mark_failed(job.id, last_error="interrupted")
        else:
            assert store.mark_canceled(job.id)
        record.status = parent_status
        record.step = "Failed" if parent_status == "failed" else "Stopped by user"
        record.content = "partial text"
        assert database.save_transcript_terminal_transition(record)

        # Resume has committed, but the process died before the history row
        # changed back to processing. Startup may already have claimed it.
        assert store.queue_checkpoint_resume(job.id, source_digest=digest, expected_attempt=1)
        if running:
            assert store.mark_running(job.id)
        if miss_preflight:
            # Also exercise a resume racing between preflight and admission.
            ctl.check_import_duplicate = AsyncMock()
        match = await _match(await submit(client), kind=kind, status="processing", expected_id=parent_id)
        assert "partial text" not in json.dumps(match)
        assert database.get_transcript_state(parent_id) == (kind, parent_status)
        assert store.get(job.id).payload["checkpointResumeRequested"] is True
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 1
        assert ctl._schedule_file_job.call_count + ctl._schedule_youtube_job.call_count == 1
        if kind == "file":
            assert [folder.name for folder in ctl.file_upload_root.iterdir()] == [parent_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "explicit",
        "no-marker",
        "string-marker",
        "integer-marker",
        "no-checkpoint",
        "wrong-parent",
        "wrong-kind",
        "failed-again",
        "canceled-again",
        "completed",
        "older",
        "deleting",
    ],
)
async def test_resume_requires_exact_active_job_and_boolean_authorization(backend, tmp_path, case):
    async with backend() as (_client, ctl):
        database.save_transcript(
            {
                "id": "stale",
                "type": "youtube",
                "sourceUrl": _URL,
                "status": "failed",
                "step": "Deleting" if case == "deleting" else "Failed",
                "content": "partial result",
            }
        )
        store = ctl._job_store
        marker = {"string-marker": "true", "integer-marker": 1}.get(case, True)
        job = store.enqueue(
            transcript_id="another" if case == "wrong-parent" else "stale",
            job_type="file" if case == "wrong-kind" else "youtube",
            job_id="job-a",
            payload={} if case == "no-marker" else {"checkpointResumeRequested": marker},
        )
        assert store.mark_running(job.id)
        if case != "no-checkpoint":
            checkpoint = store.transcription_checkpoint(
                job.id, source_digest=_DIGEST.hex(), source_path=tmp_path / "source", execution_route={}
            )
            await checkpoint.bind(manifest={"parts": [{"index": 1}]}, request_shape={})
        if case == "older":
            newer = store.enqueue(transcript_id="stale", job_type="youtube", job_id="job-z")
            assert store.mark_failed(newer.id, last_error="stopped")
            assert store.get_by_transcript_id("stale").id == newer.id
        elif case == "failed-again":
            assert store.mark_failed(job.id, last_error="interrupted")
        elif case == "canceled-again":
            assert store.mark_canceled(job.id)
        elif case == "completed":
            assert store.mark_completed(job.id)
        source = ImportSource("youtube", _VIDEO.encode("ascii"), check_duplicates=True)
        if case == "explicit":
            with pytest.raises(DuplicateImport) as match:
                database.check_import_duplicate(source)
            assert match.value.metadata["id"] == "stale"
            assert match.value.metadata["status"] == "processing"
        else:
            database.check_import_duplicate(source)


@pytest.mark.asyncio
async def test_youtube_waits_for_a_visible_but_uncommitted_parent_to_roll_back(backend, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    seen = threading.Event()
    check = database.check_import_duplicate

    def observe(source):
        try:
            check(source)
        except DuplicateImport:
            seen.set()
            raise

    monkeypatch.setattr(database, "check_import_duplicate", observe)
    async with backend() as (client, ctl), asyncio.timeout(10):
        enqueue = ctl._job_store.enqueue

        def fail_first(**kwargs):
            if not started.is_set():
                started.set()
                assert release.wait(timeout=5)
                raise OSError("no queue commit")
            return enqueue(**kwargs)

        monkeypatch.setattr(ctl._job_store, "enqueue", fail_first)
        first = asyncio.create_task(_video(client))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            second = asyncio.create_task(_video(client))
            assert await asyncio.to_thread(seen.wait, 3)
            assert not second.done()
        finally:
            release.set()
        assert (await first).status == 500
        assert (await second).status == 200
        assert len(ctl._job_store.list_pending()) == 1
        ctl._schedule_youtube_job.assert_called_once()


@pytest.mark.asyncio
async def test_checked_upload_retries_parent_writes_without_matching_itself(backend, monkeypatch):
    # Lose one write before commit and one acknowledgement after commit.
    # Neither recovery may create a second parent or suppress the only enqueue.
    write = database.save_transcript
    synchronize = database._sync_fts_row
    writes = []

    def failing_sync(conn, transcript_id):
        if len(writes) == 1:
            raise sqlite3.OperationalError("temporary write failure")
        synchronize(conn, transcript_id)

    def save_then_fail(record, **kwargs):
        writes.append(record["id"])
        write(record, **kwargs)
        if len(writes) == 2:
            raise OSError("acknowledgement lost")

    async with backend() as (client, ctl):
        monkeypatch.setattr(web_api, "_TRANSCRIPT_PERSIST_RETRY_DELAYS", (0, 0, 0))
        monkeypatch.setattr(database, "_sync_fts_row", failing_sync)
        monkeypatch.setattr(database, "save_transcript", save_then_fail)
        admitted = await _upload(client)
        assert admitted.status == 200
        job_id = (await admitted.json())["id"]
        assert writes == [job_id] * 3
        assert [job.id for job in ctl._job_store.list_pending()] == [job_id]
        await _match(await _upload(client), kind="file", status="processing", expected_id=job_id)
        ctl._schedule_file_job.assert_called_once()
