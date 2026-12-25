"""Duplicate checks against a shared SQLite history and independent HTTP controllers."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import test_import_duplicates as imports

from src import database, web_api_file_media
from src.data.import_identity import DuplicateImport, ImportSource
from src.data.job_store import JobStore

backend = imports.backend
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("submit", "phase", "separate"),
    [
        pytest.param(imports._upload, "preflight", False, id="file-preflight-shared"),
        pytest.param(imports._video, "parent-transaction", True, id="youtube-parent-tx-separate"),
        pytest.param(imports._upload, "parent-transaction", True, id="file-parent-tx-separate"),
    ],
)
async def test_other_controller_does_not_offer_rolled_back_parent(
    backend, monkeypatch, tmp_path, submit, phase, separate
):
    if separate:
        monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    enqueuing = threading.Event()
    release = threading.Event()
    ready = asyncio.Event()
    advance = asyncio.Event()
    observed = threading.Event()
    lookup = database._check_import_duplicate

    def observe(*args, **kwargs):
        try:
            lookup(*args, **kwargs)
        except DuplicateImport:
            observed.set()
            raise

    def reject(**kwargs):
        enqueuing.set()
        assert release.wait(timeout=5)
        raise OSError("no queue commit")

    async with backend() as (a, first), backend() as (b, second), asyncio.timeout(10):
        assert first._resume_jobs_lock is not second._resume_jobs_lock
        monkeypatch.setattr(database, "_check_import_duplicate", observe)
        monkeypatch.setattr(first._job_store, "enqueue", reject)
        check = second.check_import_duplicate

        async def hold_second(source):
            # Either B is just about to check, or it already saw a clean
            # preflight and will encounter A only during the final insert.
            if phase == "parent-transaction":
                await check(source)
            ready.set()
            await advance.wait()
            if phase == "preflight":
                await check(source)

        monkeypatch.setattr(second, "check_import_duplicate", hold_second)
        second_request = asyncio.create_task(submit(b))
        await ready.wait()
        first_request = asyncio.create_task(submit(a))
        try:
            assert await asyncio.to_thread(enqueuing.wait, 5.0)
            advance.set()
            assert await asyncio.to_thread(observed.wait, 5.0)
            # B must wait for A, and must release its SQLite writer so
            # that A can actually remove the parent.
            await asyncio.wait([second_request], timeout=0.05)
        finally:
            advance.set()
            release.set()
        rejected, accepted = await asyncio.gather(first_request, second_request)
        assert rejected.status == 500
        if accepted.status == 409:
            offered_id = (await accepted.json())["duplicate"]["id"]
            assert database.get_transcript_state(offered_id) is not None, "Duplicate points to a rolled-back admission"
        assert accepted.status == 200, await accepted.text()
        accepted_id = (await accepted.json())["id"]
        assert [job.id for job in second._job_store.list_pending()] == [accepted_id]
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 1
        first._schedule_file_job.assert_not_called()
        first._schedule_youtube_job.assert_not_called()
        assert second._schedule_file_job.call_count + second._schedule_youtube_job.call_count == 1


@pytest.mark.parametrize("late", [False, True], ids=["preflight", "parent-transaction"])
async def test_unsettled_admission_fails_closed_with_no_private_offer(backend, monkeypatch, late):
    async with backend() as (client, ctl):
        database.save_transcript(
            {
                "id": "c" * 32,
                "type": "youtube",
                "sourceUrl": imports._URL,
                "status": "processing",
                "step": "Queued",
                "title": "private pending title",
                "createdAt": "2099-01-01T10:00:00",
            }
        )
        if late:
            monkeypatch.setattr(ctl, "check_import_duplicate", AsyncMock())
        check = Mock(wraps=database._check_import_duplicate)
        monkeypatch.setattr(database, "_check_import_duplicate", check)
        monkeypatch.setattr(web_api_file_media, "_IMPORT_SETTLE_DELAYS", (0, 0, 0))
        response = await imports._video(client)
        assert response.status == 503
        assert (await response.json())["code"] == "duplicate_check_unavailable"
        body = await response.text()
        assert all(value not in body for value in ("private pending title", "c" * 32, imports._VIDEO))
        assert check.call_count == 3
        assert not ctl._job_store.list_pending()
        ctl._schedule_youtube_job.assert_not_called()
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 1
        allowed = await imports._video(client, query=imports._ALLOW)
        assert allowed.status == 200
        assert check.call_count == 3
        # A newer provisional row must not hide a genuine, committed match.
        await imports._match(
            await imports._video(client), kind="youtube", status="processing", expected_id=(await allowed.json())["id"]
        )
        assert check.call_count == 4
        ctl._schedule_youtube_job.assert_called_once()


@pytest.mark.parametrize(
    ("late", "separate"),
    [
        pytest.param(False, False, id="preflight-shared"),
        pytest.param(True, True, id="parent-tx-separate"),
    ],
)
async def test_confirmed_queued_job_is_offered_without_polling(backend, monkeypatch, tmp_path, late, separate):
    if separate:
        monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    async with backend() as (client, ctl):
        accepted = await imports._video(client)
        assert accepted.status == 200
        transcript_id = (await accepted.json())["id"]
        check = Mock(wraps=database._check_import_duplicate)
        monkeypatch.setattr(database, "_check_import_duplicate", check)
        if late:
            monkeypatch.setattr(ctl, "check_import_duplicate", AsyncMock())
        with monkeypatch.context() as checking:
            if not separate:
                # The shared database must use the existing history connection.
                checking.setattr(ctl._job_store, "_connect", Mock(side_effect=AssertionError))
            await imports._match(
                await imports._video(client), kind="youtube", status="processing", expected_id=transcript_id
            )
        assert check.call_count == 1
        assert [job.id for job in ctl._job_store.list_pending()] == [transcript_id]
        ctl._schedule_youtube_job.assert_called_once()


async def test_unavailable_separate_job_store_does_not_trigger_retries_or_reveal_the_error(
    backend, monkeypatch, tmp_path
):
    monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    async with backend() as (client, ctl):
        assert (await imports._video(client)).status == 200
        read = Mock(side_effect=sqlite3.OperationalError("private storage path"))
        with monkeypatch.context() as checking:
            checking.setattr(ctl._job_store, "_connect", read)
            response = await imports._video(client)
        assert response.status == 503
        assert (await response.json())["code"] == "duplicate_check_unavailable"
        assert "private storage path" not in await response.text()
        read.assert_called_once()
        assert len(ctl._job_store.list_pending()) == 1
        ctl._schedule_youtube_job.assert_called_once()


async def test_restart_does_not_offer_stale_transcribing_parent_without_job(backend):
    async with backend():
        database.save_transcript(
            {
                "id": "a" * 32,
                "type": "youtube",
                "sourceUrl": imports._URL,
                "status": "processing",
                "step": "Transcribing...",
                "createdAt": "2023-01-01T10:00:00",
                "updatedAt": "2023-01-01T10:05:00",
            }
        )
    async with backend() as (client, ctl):
        assert await ctl.resume_pending_jobs(recover_running=True) == 0
        assert ctl._job_store.get_by_transcript_id("a" * 32) is None
        response = await imports._video(client)
        assert response.status == 200, await response.text()
        assert database.get_transcript_state("a" * 32) == ("youtube", "processing")
        assert [job.id for job in ctl._job_store.list_pending()] == [(await response.json())["id"]]
        ctl._schedule_youtube_job.assert_called_once()


async def test_unicode_whitespace_only_is_not_a_completed_transcript(backend):
    blank = "\t\u00a0\u2009\u202f\u3000\n"
    async with backend() as (client, ctl):
        database.save_transcript(
            {
                "id": "b" * 32,
                "type": "youtube",
                "sourceUrl": imports._URL,
                "status": "completed",
                "step": "Completed",
                "content": blank,
            }
        )
        response = await imports._video(client)
        assert response.status == 200, await response.text()
        assert database.get_transcript("b" * 32)["content"] == blank
        ctl._schedule_youtube_job.assert_called_once()


async def _failed_checkpoint(client, ctl, monkeypatch, *, kind="file", unknown=False):
    monkeypatch.setattr(ctl, "_select_available_provider", lambda: "azure_mai")
    monkeypatch.setattr(ctl, "_provider_candidates", lambda: ["azure_mai"])
    monkeypatch.setattr(ctl, "_schedule_retry_scan", Mock())
    if kind == "file":
        monkeypatch.setattr(imports.files, "extract_audio_from_video", imports._extract)
        first = await imports._upload(client, name="recording.mp4")
    else:
        first = await imports._video(client, preferCaptions=False)
    assert first.status == 200
    original_id = (await first.json())["id"]
    record = ctl._get_history_record(original_id)
    store = ctl._job_store
    assert store.mark_running(original_id)
    route = await ctl._load_or_freeze_background_route(record, workload=kind)
    if kind == "file":
        source = Path(record.source_url)
    else:
        source = ctl._downloads_dir / original_id / "audio.mp3"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"synthetic audio")
    checkpoint = await ctl._file_transcription_checkpoint(record, source, route)
    await checkpoint.bind(manifest={"parts": [{"index": 1}, {"index": 2}]}, request_shape={})
    await checkpoint.mark_started(1)
    if not unknown:
        await checkpoint.save_success(1, {"text": "first part"})
    assert store.mark_failed(original_id, last_error="interrupted")
    record.status = "failed"
    record.step = "Failed"
    assert database.save_transcript_terminal_transition(record)
    assert store.checkpoint_resume_available(original_id) is not unknown
    return original_id, source


async def test_resume_check_reuses_the_worker_while_another_query_is_open(backend, monkeypatch):
    async with backend() as (client, ctl):
        original_id, _ = await _failed_checkpoint(client, ctl, monkeypatch, kind="youtube")
        conn = ctl._job_store._connect()
        with closing(conn.execute("SELECT id FROM jobs UNION ALL SELECT id FROM transcripts")) as rows:
            assert rows.fetchone()[0] == original_id
            for _ in range(2):
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    with database.resume_duplicate_guard(ctl._job_store._db_path, conn, original_id, "youtube"):
                        assert conn.in_transaction
            assert rows.fetchone()[0] == original_id


async def test_only_explicit_resume_can_requeue_failed_checkpoint_after_a_checked_import(backend, monkeypatch):
    async with backend() as (a, old), backend() as (b, new):
        original_id, _ = await _failed_checkpoint(a, old, monkeypatch)
        store = old._job_store
        fresh = await imports._upload(b)
        assert fresh.status == 200
        fresh_id = (await fresh.json())["id"]
        assert fresh_id != original_id
        assert [job.id for job in store.list_pending()] == [fresh_id]
        assert not store.get(original_id).payload.get("checkpointResumeRequested")

        assert await old.resume_checkpointed_transcription(original_id)
        assert {job.id for job in store.list_pending()} == {original_id, fresh_id}
        assert store.get(original_id).payload["checkpointResumeRequested"] is True
        assert not await old.resume_checkpointed_transcription(original_id)
        new._schedule_file_job.assert_called_once()


@pytest.mark.parametrize(
    ("kind", "status", "separate"),
    [
        pytest.param("file", "processing", False, id="file-processing-shared"),
        pytest.param("youtube", "completed", True, id="youtube-completed-separate"),
    ],
)
async def test_checked_resume_offers_another_import_and_allow_only_resumes_the_original(
    backend, monkeypatch, tmp_path, kind, status, separate
):
    if separate:
        monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    async with backend() as (a, old), backend() as (b, new):
        original_id, source = await _failed_checkpoint(a, old, monkeypatch, kind=kind)
        fresh = await (imports._upload(b) if kind == "file" else imports._video(b))
        assert fresh.status == 200
        fresh_id = (await fresh.json())["id"]
        if status == "completed":
            imports._complete(new, fresh_id)
        path = f"/api/transcripts/{original_id}/resume-file"
        rejected = await a.post(path + imports._CHECK)
        await imports._match(rejected, kind=kind, status=status, expected_id=fresh_id)
        assert rejected.headers["X-Scriber-Correlation-Id"] == original_id
        assert database.get_transcript_state(original_id) == (kind, "failed")
        store = old._job_store
        assert store.checkpoint_resume_available(original_id)
        assert not store.get(original_id).payload.get("checkpointResumeRequested")
        assert source.is_file()
        confirmed = await a.post(path + imports._ALLOW)
        assert confirmed.status == 202
        assert await confirmed.json() == {"success": True, "id": original_id}
        assert store.get(original_id).payload["checkpointResumeRequested"] is True
        assert not store.get(fresh_id).payload.get("checkpointResumeRequested")
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 2


@pytest.mark.parametrize("legacy", [False, True])
async def test_checked_resume_never_treats_the_prepared_audio_or_filename_as_an_original_key(
    backend, monkeypatch, legacy
):
    async with backend() as (client, ctl):
        original_id, source = await _failed_checkpoint(client, ctl, monkeypatch)
        assert source.read_bytes() != imports._MEDIA
        if legacy:
            with database._get_connection() as conn:
                conn.execute("UPDATE transcripts SET import_key = NULL WHERE id = ?", (original_id,))
        other = await imports._upload(
            client, name="recording.mp4", body=imports._MEDIA if legacy else source.read_bytes()
        )
        assert other.status == 200
        response = await client.post(f"/api/transcripts/{original_id}/resume-file?duplicates=check")
        assert response.status == 202
        assert (await response.json())["id"] == original_id


@pytest.mark.parametrize(
    ("query", "problem"),
    [
        pytest.param(imports._ALLOW, "unknown-provider", id="allow-unknown-provider"),
        pytest.param(imports._ALLOW, "changed-source", id="allow-changed-source"),
        pytest.param(imports._CHECK, "missing-source", id="check-missing-source"),
    ],
)
async def test_resume_duplicate_option_never_authorizes_an_unsafe_checkpoint(backend, monkeypatch, query, problem):
    async with backend() as (client, ctl):
        original_id, source = await _failed_checkpoint(client, ctl, monkeypatch, unknown=problem == "unknown-provider")
        assert (await imports._upload(client)).status == 200
        if problem == "changed-source":
            source.write_bytes(b"different audio")
        elif problem == "missing-source":
            source.unlink()
        response = await client.post(f"/api/transcripts/{original_id}/resume-file" + query)
        assert response.status == 409
        assert set(await response.json()) == {"message", "correlationId"}
        assert not ctl._job_store.get(original_id).payload.get("checkpointResumeRequested")
        assert database.get_transcript_state(original_id) == ("file", "failed")


async def test_resume_rejects_ambiguous_duplicate_policy_before_reading_any_source(backend, monkeypatch):
    async with backend() as (client, ctl):
        resume = AsyncMock(return_value=True)
        monkeypatch.setattr(ctl, "resume_checkpointed_transcription", resume)
        for query in ("?duplicates=", "?duplicates=unknown", "?duplicates=check&duplicates=allow"):
            response = await client.post(f"/api/transcripts/{'f' * 32}/resume-file" + query)
            assert response.status == 400, f"expected 400 for {query=}"
        resume.assert_not_awaited()


@pytest.mark.parametrize(
    ("reason", "separate"),
    [
        pytest.param("uncommitted", False, id="uncommitted-shared"),
        pytest.param("unreadable", True, id="unreadable-separate"),
        pytest.param("invalid-key", False, id="invalid-key-shared"),
    ],
)
async def test_resume_check_fails_closed_without_consuming_the_checkpoint(
    backend, monkeypatch, tmp_path, reason, separate
):
    if separate:
        monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    async with backend() as (client, ctl):
        original_id, source = await _failed_checkpoint(client, ctl, monkeypatch)
        if reason == "uncommitted":
            database.save_transcript(
                {"id": "c" * 32, "type": "file", "status": "processing", "step": "Queued", "title": "private"},
                import_source=ImportSource("file", imports._DIGEST),
            )
        elif reason == "invalid-key":
            with database._get_connection() as conn:
                conn.execute("UPDATE transcripts SET import_key = ? WHERE id = ?", (b"private", original_id))
        else:
            monkeypatch.setattr(
                database, "_check_import_duplicate", Mock(side_effect=sqlite3.OperationalError("private storage path"))
            )
        response = await client.post(f"/api/transcripts/{original_id}/resume-file?duplicates=check")
        assert response.status == 503
        assert response.headers["Cache-Control"] == "no-store"
        assert (await response.json())["code"] == "duplicate_check_unavailable"
        body = await response.text()
        assert all(value not in body for value in ("private", str(source), imports._DIGEST.hex(), "c" * 32))
        assert database.get_transcript_state(original_id) == ("file", "failed")
        assert ctl._job_store.checkpoint_resume_available(original_id)
        assert not ctl._job_store.list_pending()
        assert source.is_file()
        ctl._schedule_file_job.assert_called_once()


async def test_checked_resume_holds_history_until_the_queue_marker_is_durable(backend, monkeypatch, tmp_path):
    monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    async with backend() as (a, old), backend() as (b, new), asyncio.timeout(10):
        original_id, _ = await _failed_checkpoint(a, old, monkeypatch)
        checked = threading.Event()
        inserting = threading.Event()
        commit = threading.Event()
        lookup = database._check_import_duplicate
        save = database.save_transcript

        def hold_checked_resume(conn, source, **kwargs):
            lookup(conn, source, **kwargs)
            if kwargs.get("exclude_id") == original_id:
                assert conn.in_transaction
                checked.set()
                assert commit.wait(timeout=5)

        def detect_other_insert(record, **kwargs):
            if kwargs.get("import_source") is not None:
                inserting.set()
            return save(record, **kwargs)

        monkeypatch.setattr(database, "_check_import_duplicate", hold_checked_resume)
        monkeypatch.setattr(database, "save_transcript", detect_other_insert)
        resumed = asyncio.create_task(a.post(f"/api/transcripts/{original_id}/resume-file?duplicates=check"))
        try:
            assert await asyncio.to_thread(checked.wait, 5.0)
            competing = asyncio.create_task(imports._upload(b))
            assert await asyncio.to_thread(inserting.wait, 5.0)
            assert not competing.done()
        finally:
            commit.set()
        accepted, rejected = await asyncio.gather(resumed, competing)
        assert accepted.status == 202
        await imports._match(rejected, kind="file", status="processing", expected_id=original_id)
        assert [job.id for job in old._job_store.list_pending()] == [original_id]
        assert database.load_transcript_metadata_page(include_incomplete=True)["total"] == 1
        new._schedule_file_job.assert_not_called()
