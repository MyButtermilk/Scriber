"""Duplicate checks against a shared SQLite history and independent HTTP controllers."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import test_import_duplicates as imports

from src import database, web_api_file_media
from src.data.import_identity import DuplicateImport
from src.data.job_store import JobStore

backend = imports.backend
pytestmark = pytest.mark.asyncio


@pytest.fixture(params=[False, True], ids=["shared-store", "separate-job-store"])
def separate_store(request, monkeypatch, tmp_path):
    if request.param:
        monkeypatch.setattr(imports, "JobStore", lambda _: JobStore(tmp_path / "jobs.db"))
    return request.param


@pytest.mark.parametrize("submit", [imports._upload, imports._video], ids=["file", "youtube"])
@pytest.mark.parametrize("phase", ["preflight", "parent-transaction"])
@pytest.mark.usefixtures("separate_store")
async def test_other_controller_does_not_offer_rolled_back_parent(backend, monkeypatch, submit, phase):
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
            assert await asyncio.to_thread(enqueuing.wait, 3)
            advance.set()
            assert await asyncio.to_thread(observed.wait, 3)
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


@pytest.mark.parametrize("late", [False, True], ids=["preflight", "parent-transaction"])
async def test_confirmed_queued_job_is_offered_without_polling(backend, monkeypatch, separate_store, late):
    async with backend() as (client, ctl):
        accepted = await imports._video(client)
        assert accepted.status == 200
        transcript_id = (await accepted.json())["id"]
        check = Mock(wraps=database._check_import_duplicate)
        monkeypatch.setattr(database, "_check_import_duplicate", check)
        if late:
            monkeypatch.setattr(ctl, "check_import_duplicate", AsyncMock())
        with monkeypatch.context() as checking:
            if not separate_store:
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


@pytest.mark.usefixtures("separate_store")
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


@pytest.mark.parametrize("blank", ["\u00a0", "\t\u2009\u202f\u3000\n"])
async def test_unicode_whitespace_only_is_not_a_completed_transcript(backend, blank):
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


async def test_only_explicit_resume_can_requeue_failed_checkpoint_after_a_checked_import(backend, monkeypatch):
    async with backend() as (a, old), backend() as (b, new):
        monkeypatch.setattr(old, "_select_available_provider", lambda: "azure_mai")
        monkeypatch.setattr(new, "_select_available_provider", lambda: "azure_mai")
        monkeypatch.setattr(old, "_schedule_retry_scan", Mock())
        first = await imports._upload(a)
        assert first.status == 200
        original_id = (await first.json())["id"]
        record = old._get_history_record(original_id)
        store = old._job_store
        assert store.mark_running(original_id)
        route = await old._load_or_freeze_background_route(record, workload="file")
        checkpoint = await old._file_transcription_checkpoint(record, Path(record.source_url), route)
        await checkpoint.bind(manifest={"parts": [{"index": 1}, {"index": 2}]}, request_shape={})
        await checkpoint.mark_started(1)
        await checkpoint.save_success(1, {"text": "first part"})
        assert store.mark_failed(original_id, last_error="interrupted")
        record.status = "failed"
        record.step = "Failed"
        assert database.save_transcript_terminal_transition(record)
        assert store.checkpoint_resume_available(original_id)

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
