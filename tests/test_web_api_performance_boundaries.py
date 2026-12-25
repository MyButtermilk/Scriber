import asyncio
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import web_api


class _UnstartedPipeline:
    def __init__(self) -> None:
        self.stop_calls = 0

    async def stop(self) -> None:
        self.stop_calls += 1


def _audio_claim() -> web_api.AudioAdmissionClaim:
    return web_api.AudioAdmissionClaim(
        owner_kind="live_mic",
        owner_id="performance-boundary-session",
        controller_id="performance-boundary-controller",
        state_version=1,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-07-15T00:00:00Z",
    )


def _shutdown_controller(store) -> web_api.ScriberWebController:
    controller = web_api.ScriberWebController.__new__(web_api.ScriberWebController)
    controller._retry_scheduler = MagicMock()
    controller._audio_admission_store = store
    controller._audio_controller_id = "performance-boundary-controller"
    controller._persistent_audio_claim = _audio_claim()
    controller._live_mic_start_in_progress_generation = None
    controller._live_mic_cancel_start_generation = None
    controller._pending_live_mic_start = None
    controller._pending_hotkey_toggle = False

    async def confirm_native_stop(**_kwargs) -> bool:
        return True

    controller._emergency_stop_pipeline = confirm_native_stop
    return controller


@pytest.mark.asyncio
async def test_file_pipeline_construction_keeps_event_loop_responsive(
    monkeypatch,
):
    build_started = threading.Event()
    finish_build = threading.Event()
    build_threads: list[int] = []
    event_loop_thread = threading.get_ident()
    pipeline = _UnstartedPipeline()

    def blocking_builder(*_args, **_kwargs):
        build_threads.append(threading.get_ident())
        build_started.set()
        assert finish_build.wait(timeout=15.0)
        return pipeline

    monkeypatch.setattr(web_api, "_create_scriber_pipeline", blocking_builder)

    build_task = asyncio.create_task(web_api._create_scriber_pipeline_off_loop(service_name="test"))
    assert await asyncio.wait_for(asyncio.to_thread(build_started.wait, 5.0), timeout=5.0)

    heartbeat = asyncio.Event()
    asyncio.get_running_loop().call_soon(heartbeat.set)
    await asyncio.wait_for(heartbeat.wait(), timeout=0.1)
    assert not build_task.done()

    finish_build.set()
    assert await asyncio.wait_for(build_task, timeout=5.0) is pipeline
    assert build_threads == [build_threads[0]]
    assert build_threads[0] != event_loop_thread
    assert pipeline.stop_calls == 0


@pytest.mark.asyncio
async def test_cancelled_file_pipeline_construction_waits_and_cleans_up(
    monkeypatch,
):
    build_started = threading.Event()
    finish_build = threading.Event()
    pipeline = _UnstartedPipeline()

    def blocking_builder(*_args, **_kwargs):
        build_started.set()
        assert finish_build.wait(timeout=15.0)
        return pipeline

    monkeypatch.setattr(web_api, "_create_scriber_pipeline", blocking_builder)

    build_task = asyncio.create_task(web_api._create_scriber_pipeline_off_loop(service_name="test"))
    assert await asyncio.wait_for(asyncio.to_thread(build_started.wait, 5.0), timeout=5.0)
    build_task.cancel()
    await asyncio.sleep(0)
    assert not build_task.done()

    finish_build.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(build_task, timeout=5.0)
    assert pipeline.stop_calls == 1


@pytest.mark.asyncio
async def test_pipeline_preload_runs_once_off_loop_and_the_factory_joins_it(monkeypatch):
    import_started = threading.Event()
    finish_import = threading.Event()
    import_threads: list[int] = []
    pipeline = _UnstartedPipeline()

    class ColdPipelineModule:
        _AnalyzerCache = SimpleNamespace(discard_vad_cache=lambda: None)

        @staticmethod
        def invalidate_mic_device_resolution_cache():
            return None

        @property
        def ScriberPipeline(self):
            import_threads.append(threading.get_ident())
            import_started.set()
            assert finish_import.wait(timeout=5.0)
            return lambda **_kwargs: pipeline

    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "_invalidate_mic_device_resolution_cache_impl", None)
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", None)
    monkeypatch.setitem(sys.modules, "src.pipeline", ColdPipelineModule())

    web_api._preload_scriber_pipeline_runtime()
    assert await asyncio.to_thread(import_started.wait, 5.0)
    web_api._preload_scriber_pipeline_runtime()
    build = asyncio.create_task(web_api._create_scriber_pipeline_off_loop(service_name="test"))
    await asyncio.sleep(0.02)
    assert not build.done()

    finish_import.set()
    assert await asyncio.wait_for(build, timeout=5.0) is pipeline
    web_api._preload_scriber_pipeline_runtime()
    assert len(import_threads) == 1
    assert import_threads[0] != threading.get_ident()


@pytest.mark.asyncio
async def test_failed_pipeline_preload_stays_silent_and_the_factory_reports_the_error(monkeypatch):
    attempts: list[int] = []
    attempted = threading.Event()

    def fail():
        attempts.append(threading.get_ident())
        attempted.set()
        raise RuntimeError("damaged runtime")

    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "_load_scriber_pipeline_runtime", fail)
    unhandled: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unhandled.append(context))

    web_api._preload_scriber_pipeline_runtime()
    assert await asyncio.to_thread(attempted.wait, 5.0)
    with pytest.raises(RuntimeError, match="damaged runtime"):
        await web_api._create_scriber_pipeline_off_loop(service_name="test")
    assert len(attempts) == 2
    assert unhandled == []


@pytest.mark.asyncio
async def test_shutdown_audio_release_does_not_stall_event_loop():
    release_started = threading.Event()
    finish_release = threading.Event()

    class _BlockingStore:
        def __init__(self) -> None:
            self.released: list[web_api.AudioAdmissionClaim] = []

        def release(self, claim):
            release_started.set()
            assert finish_release.wait(timeout=5.0)
            self.released.append(claim)
            return True

    store = _BlockingStore()
    controller = _shutdown_controller(store)
    owner = web_api._audio_admission_owner(controller)
    started = time.perf_counter()

    controller.begin_shutdown()
    release_task = asyncio.create_task(owner.close(task_drain_timeout_seconds=1.0))

    begin_shutdown_ms = (time.perf_counter() - started) * 1_000
    assert begin_shutdown_ms < 50.0
    for _ in range(150):
        if release_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert release_started.is_set()

    heartbeat = asyncio.Event()
    asyncio.get_running_loop().call_soon(heartbeat.set)
    await asyncio.wait_for(heartbeat.wait(), timeout=0.1)
    assert not release_task.done()

    finish_release.set()
    assert await asyncio.wait_for(release_task, timeout=5.0) == 0
    assert store.released == [_audio_claim()]


@pytest.mark.asyncio
async def test_cancelled_shutdown_audio_release_observes_cleanup_boundary():
    release_started = threading.Event()
    finish_release = threading.Event()

    class _BlockingStore:
        def __init__(self) -> None:
            self.released: list[web_api.AudioAdmissionClaim] = []

        def release(self, claim):
            release_started.set()
            assert finish_release.wait(timeout=5.0)
            self.released.append(claim)
            return True

    store = _BlockingStore()
    controller = _shutdown_controller(store)
    owner = web_api._audio_admission_owner(controller)
    controller.begin_shutdown()
    release_task = asyncio.create_task(owner.close(task_drain_timeout_seconds=1.0))
    for _ in range(150):
        if release_started.is_set():
            break
        await asyncio.sleep(0.01)
    assert release_started.is_set()
    # The executor starts immediately, while the observing task is scheduled
    # on the next loop turn. Ensure the observer reached its shielded await
    # before exercising cancellation.
    await asyncio.sleep(0)
    assert not release_task.done()

    release_task.cancel()
    await asyncio.sleep(0)
    assert not release_task.done()

    finish_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(release_task, timeout=5.0)
    assert store.released == [_audio_claim()]
