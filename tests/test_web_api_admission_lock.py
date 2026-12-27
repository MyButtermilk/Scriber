"""Verify that startup can distinguish a paused backend from a crashed one."""

import asyncio
import multiprocessing
import os
from unittest.mock import patch

import pytest


def _exit_during_admission(history, key, ready, finish):
    # A spawned interpreter has no pytest fixtures. Keep its imports offline
    # and scoped to the synthetic history inherited from controller_database.
    with patch("dotenv.dotenv_values", return_value={}), patch("dotenv.load_dotenv", return_value=False):
        from src.web_api_jobs_routes import _reserve_admission

    lease = _reserve_admission(history, key)
    assert lease is not None
    other = _reserve_admission(history, "unrelated")
    assert other is not None
    other()
    ready.set()
    assert finish.wait(30)
    os._exit(23)  # Simulate a crash, deliberately skipping Python cleanup.


@pytest.mark.asyncio
async def test_orphan_retry_only_reclaims_after_owner_process_exit(controller_database, offline_audio_inventory):
    from src import database
    from src.data.job_store import JobStore
    from src.web_api import ScriberWebController

    key = "bc" * 16
    context = multiprocessing.get_context("spawn")
    ready, finish = context.Event(), context.Event()
    owner = context.Process(target=_exit_during_admission, args=(controller_database, key, ready, finish))
    peer = ScriberWebController(
        asyncio.get_running_loop(), job_store=JobStore(controller_database.with_name("jobs.db"))
    )
    peer._job_retry_base_seconds = 60.0
    try:
        owner.start()
        assert await asyncio.to_thread(ready.wait, 20)
        source = peer.file_upload_root / key / "synthetic.wav"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"synthetic upload")
        queued = {"status": "processing", "step": "Queued", "title": source.name}
        database.save_transcript({**queued, "type": "file", "id": key})
        database.save_transcript({**queued, "type": "youtube", "id": "unrelated"})

        assert await peer.resume_pending_jobs(recover_running=True) == 0
        assert not database.transcript_exists_or_raise("unrelated")
        assert await peer.resume_pending_jobs() == 0
        assert database.transcript_exists_or_raise(key)
        assert source.read_bytes() == b"synthetic upload"
        assert set(peer._startup_orphan_admissions) == {key}

        finish.set()
        await asyncio.to_thread(owner.join, 10)
        assert owner.exitcode == 23
        assert await peer.resume_pending_jobs() == 0
        assert not database.transcript_exists_or_raise(key)
        assert not source.parent.exists()
        assert not peer._startup_orphan_admissions
        (sidecar,) = controller_database.parent.glob("*.admissions.lock")
        assert sidecar.stat().st_size == 0
    finally:
        finish.set()
        if owner.is_alive():
            await asyncio.to_thread(owner.join, 10)
        owner.close()
        await peer.drain_background_tasks_for_shutdown(timeout_seconds=0.5)
        peer.shutdown()
        peer.close_persistence_stores()
