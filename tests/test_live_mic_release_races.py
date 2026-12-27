"""Lease supersession at the two Live Mic release points after publication."""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta

import pytest
from test_live_mic_cold_capture import cold_mic as cold_mic

from src import pipeline, web_api
from src.config import Config
from src.data.audio_admission_store import AudioAdmissionStore


@pytest.fixture
def competing_capture(cold_mic, monkeypatch):
    """Take the SQLite lease and wait for its real heartbeat to enter emergency stop."""
    ctl, _sidecar, _received, _complete = cold_mic
    owner = web_api._audio_admission_owner(ctl)
    owner.heartbeat_seconds = 0.02
    rival = AudioAdmissionStore(owner.store.db_path, now=lambda: datetime.now(UTC) + timedelta(seconds=80))
    emergency = asyncio.Event()
    stop = ctl._emergency_stop_pipeline_owned

    async def observe_loss(**kwargs):
        emergency.set()
        return await stop(**kwargs)

    async def take_lease():
        foreign = rival.acquire(owner_kind="live_mic", owner_id="second", controller_id="other", ttl_seconds=60)
        await asyncio.wait_for(emergency.wait(), timeout=2)
        assert ctl._listening_lock.locked() and owner.current is not None
        return foreign

    monkeypatch.setattr(ctl, "_emergency_stop_pipeline_owned", observe_loss)
    try:
        yield owner, rival, take_lease
    finally:
        rival.close()


@pytest.mark.asyncio
async def test_live_mic_eos_and_loss_share_one_confirmed_native_stop(cold_mic, competing_capture, monkeypatch):
    ctl, sidecar, received, complete = cold_mic
    owner, rival, take_lease = competing_capture
    eos, proceed, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = ctl._on_live_mic_capture_stopped

    async def pause_at_eos(**kwargs):
        eos.set()
        await proceed.wait()
        queued.set()
        await release(**kwargs)

    monkeypatch.setattr(ctl, "_on_live_mic_capture_stopped", pause_at_eos)
    assert await ctl.start_listening() is None
    await asyncio.wait_for(complete.wait(), timeout=3)
    for _ in range(10):
        sidecar.speak()
    assert ctl.request_async_stop_listening()["stopScheduled"]
    stop = ctl._background_stop_task
    try:
        await asyncio.wait_for(eos.wait(), timeout=3)
        # A concurrent admission check can queue EOS first and loss second.
        async with ctl._listening_lock:
            proceed.set()
            await asyncio.wait_for(queued.wait(), timeout=2)
            foreign = await take_lease()
    finally:
        proceed.set()
    assert await asyncio.wait_for(asyncio.shield(stop), timeout=2) is None
    assert received == list(range(1, 12))
    assert len(sidecar.stops) == 1 and not sidecar.live
    assert owner.current is None and rival.active() == foreign
    assert not ctl._is_stopping and ctl._pending_live_mic_native_cleanup is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_cleanup", [False, True])
async def test_failed_live_mic_releases_only_after_its_recording_ring_stops(
    cold_mic, competing_capture, monkeypatch, cancel_cleanup
):
    ctl, sidecar, received, _complete = cold_mic
    owner, rival, take_lease = competing_capture
    ctl._mic_prewarm.stop(reason="test_always_on_disabled")
    monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0)
    retiring, proceed = asyncio.Event(), asyncio.Event()
    stop_ring = ctl._stop_unretained_mic_prewarm

    @contextlib.asynccontextmanager
    async def fail_setup(_pipeline):
        raise RuntimeError("synthetic setup failure")
        yield

    async def pause_retirement(*, reason):
        if reason == "live_mic_pipeline_ended_before_audio_cleanup":
            retiring.set()
            await proceed.wait()
        return await stop_ring(reason=reason)

    monkeypatch.setattr(pipeline.ScriberPipeline, "_provider_session", fail_setup)
    monkeypatch.setattr(ctl, "_stop_unretained_mic_prewarm", pause_retirement)
    assert await ctl.start_listening() is None
    try:
        await asyncio.wait_for(retiring.wait(), timeout=3)
        assert sidecar.idle is not None
        session_id = ctl._session_id
        foreign = await take_lease()
        if cancel_cleanup:
            cleanup = next(t for t in asyncio.all_tasks() if t.get_name() == "pipeline_completion_cleanup")
            cleanup.cancel("shutdown during ring retirement")
            await asyncio.sleep(0)
            cleanup.cancel("repeated cancellation")
    finally:
        proceed.set()
    assert await ctl._wait_for_detached_tasks() == 0
    if cancel_cleanup:
        assert cleanup.cancelled()
    assert any(record.id == session_id and record.status == "failed" for record in ctl._history)
    assert owner.current is None and rival.active() == foreign
    assert not sidecar.live and sidecar.idle is None and not received
    assert not ctl._is_listening and ctl._pending_live_mic_native_cleanup is None
