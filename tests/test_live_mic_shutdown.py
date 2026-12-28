"""Shutdown and lease loss during cold Live Mic admission with an in-memory sidecar."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from test_live_mic_cold_capture import cold_mic as cold_mic

from src import web_api
from src.config import Config
from src.data.audio_admission_store import AudioAdmissionStore


def _hold_cold_import(ctl, monkeypatch, *, always_on=True, fail=False):
    loop = asyncio.get_running_loop()
    importing = asyncio.Event()
    resume = threading.Event()
    load = web_api._load_scriber_pipeline_runtime

    def blocked_import():
        loop.call_soon_threadsafe(importing.set)
        assert resume.wait(5)
        if fail:
            raise RuntimeError("synthetic import failure")
        return load()

    if not always_on:
        ctl._mic_prewarm.stop(reason="test_always_on_disabled")
        monkeypatch.setattr(Config, "MIC_ALWAYS_ON", False)
        monkeypatch.setattr(Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0)
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", blocked_import)
    return importing, resume


@pytest.mark.asyncio
@pytest.mark.parametrize("always_on", [True, False])
async def test_shutdown_budget_expires_before_live_mic_import_finishes(cold_mic, monkeypatch, always_on):
    ctl, sidecar, received, _complete = cold_mic
    importing, resume = _hold_cold_import(ctl, monkeypatch, always_on=always_on)
    owner = web_api._audio_admission_owner(ctl)
    release = Mock(wraps=owner.store.release)
    monkeypatch.setattr(owner.store, "release", release)
    start = asyncio.create_task(ctl.start_listening())
    try:
        await asyncio.wait_for(importing.wait(), timeout=3)
        claim = owner.current
        assert claim is not None and ctl._listening_lock.locked()
        assert sidecar.live if always_on else sidecar.idle is not None
        for _ in range(2):
            drain = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.02))
            done, _ = await asyncio.wait({drain}, timeout=1)
            assert done and drain.result() > 0
            assert not start.done()
            assert owner.current == owner.store.active() == claim
            release.assert_not_called()
        # A stuck import must not keep recording, even though its worker
        # and the lease still belong to the controller until rollback.
        async with asyncio.timeout(1):
            while sidecar.live or sidecar.idle is not None:
                await asyncio.sleep(0.001)
        assert not start.done()
    finally:
        resume.set()
        await asyncio.wait_for(asyncio.gather(start, return_exceptions=True), timeout=2)

    assert start.cancelled()
    assert await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0) == 0
    release.assert_called_once_with(claim)
    assert owner.current is None and owner.store.active() is None
    assert not ctl._listening_lock.locked()
    assert ctl._pending_live_mic_native_cleanup is None
    assert ctl._live_mic_start_task is None
    assert not sidecar.live and sidecar.idle is None
    assert not received and ctl._pipeline_task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("always_on", [True, False])
async def test_cancelled_shutdown_retains_unconfirmed_cold_capture_until_retry(cold_mic, monkeypatch, always_on):
    ctl, sidecar, received, _complete = cold_mic
    importing, resume = _hold_cold_import(ctl, monkeypatch, always_on=always_on)
    owner = web_api._audio_admission_owner(ctl)
    release = Mock(wraps=owner.store.release)
    monkeypatch.setattr(owner.store, "release", release)
    start = asyncio.create_task(ctl.start_listening())
    try:
        await asyncio.wait_for(importing.wait(), timeout=3)
        claim = owner.current
        assert claim is not None
        sidecar.unconfirmed_stops = sidecar.unconfirmed_prewarm_stops = 30
        drain = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0), eager_start=True)
        drain.cancel("cancel shutdown")
        with pytest.raises(asyncio.CancelledError):
            await drain
        assert not start.done()
        with pytest.raises(RuntimeError, match="closed"):
            await owner.acquire(owner_kind="live_mic", owner_id=claim.owner_id)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start, timeout=2)
        with pytest.raises(RuntimeError, match="could not confirm native-audio cleanup"):
            await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0)
        assert owner.current == owner.store.active() == claim
        assert ctl._pending_live_mic_native_cleanup[0] == claim.owner_id
        release.assert_not_called()
    finally:
        resume.set()
        sidecar.unconfirmed_stops = sidecar.unconfirmed_prewarm_stops = 0
        await asyncio.gather(start, return_exceptions=True)

    assert await ctl.drain_background_tasks_for_shutdown(timeout_seconds=15.0) == 0
    release.assert_called_once_with(claim)
    assert owner.current is None and owner.store.active() is None
    assert ctl._pending_live_mic_native_cleanup is None
    assert not sidecar.live and sidecar.idle is None and not received


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed_import", "stop", "normal_import"])
async def test_live_mic_loses_lease_while_importing(cold_mic, monkeypatch, outcome):
    ctl, sidecar, received, _complete = cold_mic
    importing, resume = _hold_cold_import(ctl, monkeypatch, fail=outcome == "failed_import")
    owner = web_api._audio_admission_owner(ctl)
    owner.heartbeat_seconds = 0.02
    rival = AudioAdmissionStore(owner.store.db_path, now=lambda: datetime.now(UTC) + timedelta(seconds=80))
    start = asyncio.create_task(ctl.start_listening())
    try:
        await asyncio.wait_for(importing.wait(), timeout=3)
        assert owner.current and sidecar.live and ctl._listening_lock.locked()
        foreign = rival.acquire(owner_kind="live_mic", owner_id="second", controller_id="other", ttl_seconds=60)
        async with asyncio.timeout(1):
            while owner._active_loss_barrier() is None:
                await asyncio.sleep(0.001)
        if outcome == "stop":
            assert ctl.request_async_stop_listening()["stopAccepted"]
        async with asyncio.timeout(1):
            while sidecar.live:
                await asyncio.sleep(0.001)
        assert not start.done() and rival.active() == foreign
        resume.set()
        (result,) = await asyncio.wait_for(asyncio.gather(start, return_exceptions=True), timeout=1)
        if outcome == "failed_import":
            assert isinstance(result, RuntimeError) and str(result) == "synthetic import failure"
        else:
            assert result is None
        if ctl._background_stop_task is not None:
            await asyncio.wait_for(ctl._background_stop_task, timeout=1)
        async with asyncio.timeout(1):
            while owner.current is not None:
                await asyncio.sleep(0.001)
        assert rival.active() == foreign
        assert not sidecar.live and len(sidecar.stops) == 1
        assert not received and ctl._pipeline_task is None
        assert not ctl._listening_lock.locked()
        assert ctl._pending_live_mic_native_cleanup is None
    finally:
        resume.set()
        await asyncio.gather(start, return_exceptions=True)
        rival.close()
