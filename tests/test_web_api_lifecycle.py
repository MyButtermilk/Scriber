import asyncio
import builtins
import hashlib
import json
import os
import sys
import threading
import time
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src import web_api
from src.core.provider_errors import provider_transport_error
from src.web_api import ScriberWebController, TranscriptRecord


class _FakeMicPrewarmManager:
    instances: list[_FakeMicPrewarmManager] = []

    def __init__(self):
        self.active = False
        self.temporary = False
        self.pause_calls = 0
        self.resume_calls = 0
        self.stop_calls = 0
        self.stop_reasons: list[str] = []
        self.quiesce_calls = 0
        self.refresh_resume_calls = 0
        self.ensure_calls = 0
        type(self).instances.append(self)

    @property
    def is_active(self) -> bool:
        return self.active

    def pause_for_active_capture(self) -> None:
        self.pause_calls += 1
        self.active = False

    def resume_after_active_capture(
        self,
        *,
        temporary: bool = False,
        prebuffer_ms: int | None = None,
    ) -> bool:
        self.resume_calls += 1
        self.last_prebuffer_ms = prebuffer_ms
        self.temporary = bool(temporary and not web_api.Config.MIC_ALWAYS_ON)
        self.active = bool(web_api.Config.MIC_ALWAYS_ON or temporary)
        if not self.active:
            self.stop_calls += 1
        return self.active

    def update_input_devices(self, devices) -> None:
        pass

    def finish_capture_without_prewarm(self) -> None:
        self.active = False

    def quiesce_for_device_refresh(self) -> None:
        self.quiesce_calls += 1
        self.active = False

    def resume_after_device_refresh(self) -> bool:
        self.refresh_resume_calls += 1
        self.active = bool(web_api.Config.MIC_ALWAYS_ON)
        return self.active

    def restart_for_route_change(self) -> bool:
        self.stop(reason="settings_route_changed")
        return self.resume_after_active_capture()

    def ensure_healthy(self, *, reason: str = "watchdog", max_callback_gap_seconds=None) -> bool:
        self.ensure_calls += 1
        self.active = bool(web_api.Config.MIC_ALWAYS_ON or self.temporary)
        return self.active

    def diagnostic_snapshot(self) -> dict:
        return {
            "active": self.active,
            "temporaryIdlePrewarm": self.temporary,
            "ensureCalls": self.ensure_calls,
        }

    def attach_active_capture(self, *_args, **_kwargs):
        return None

    def detach_active_capture(self, *_args, **_kwargs):
        return self.active

    def stop(self, *, reason: str = "stop") -> None:
        self.stop_calls += 1
        self.stop_reasons.append(reason)
        self.active = False
        self.temporary = False


class _FakeRustMicPrewarmManager(_FakeMicPrewarmManager):
    engine = "rust-wasapi"
    instances: list[_FakeRustMicPrewarmManager] = []


def test_startup_prewarm_defaults_follow_mic_always_on(monkeypatch):
    monkeypatch.delenv("SCRIBER_PREWARM_MODELS_ON_STARTUP", raising=False)
    monkeypatch.delenv("SCRIBER_PREWARM_STT_ON_STARTUP", raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)

    assert web_api._prewarm_models_on_startup() is False
    assert web_api._prewarm_stt_on_startup() is False

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)

    assert web_api._prewarm_models_on_startup() is True
    assert web_api._prewarm_stt_on_startup() is True


def test_startup_prewarm_flags_still_opt_in_without_mic_always_on(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setenv("SCRIBER_PREWARM_MODELS_ON_STARTUP", "1")
    monkeypatch.setenv("SCRIBER_PREWARM_STT_ON_STARTUP", "enabled")

    assert web_api._prewarm_models_on_startup() is True
    assert web_api._prewarm_stt_on_startup() is True


def test_startup_prewarm_explicit_zero_overrides_mic_always_on(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setenv("SCRIBER_PREWARM_MODELS_ON_STARTUP", "0")
    monkeypatch.setenv("SCRIBER_PREWARM_STT_ON_STARTUP", "off")

    assert web_api._prewarm_models_on_startup() is False
    assert web_api._prewarm_stt_on_startup() is False


def test_soniox_stt_prewarm_uses_lazy_pipecat_runtime_import(monkeypatch):
    import_runtime = MagicMock()
    monkeypatch.setattr(web_api, "import_provider_runtime_module", import_runtime)

    web_api._prewarm_stt_service("soniox")

    import_runtime.assert_called_once_with("soniox", "pipecat.services.soniox.stt")


def test_cold_device_cache_invalidation_does_not_import_pipeline(monkeypatch):
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "_invalidate_mic_device_resolution_cache_impl", None)
    monkeypatch.setattr(web_api, "_pipeline_cache_invalidation_pending", False)
    monkeypatch.delitem(sys.modules, "src.pipeline", raising=False)

    web_api.invalidate_mic_device_resolution_cache()

    assert "src.pipeline" not in sys.modules
    assert web_api._pipeline_cache_invalidation_pending is True


def test_pending_device_cache_invalidation_runs_once_after_lazy_import(monkeypatch):
    invalidations: list[str] = []

    class _LazyPipeline:
        pass

    fake_pipeline_module = types.ModuleType("src.pipeline")
    fake_pipeline_module.ScriberPipeline = _LazyPipeline
    fake_pipeline_module._AnalyzerCache = types.SimpleNamespace(discard_vad_cache=lambda: None)
    fake_pipeline_module.invalidate_mic_device_resolution_cache = lambda: invalidations.append("invalidated")
    monkeypatch.setitem(sys.modules, "src.pipeline", fake_pipeline_module)
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "_invalidate_mic_device_resolution_cache_impl", None)
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", None)
    monkeypatch.setattr(web_api, "_pipeline_cache_invalidation_pending", True)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)

    loaded = web_api._load_scriber_pipeline_runtime()

    assert loaded is _LazyPipeline
    assert invalidations == ["invalidated"]
    assert web_api._pipeline_cache_invalidation_pending is False

    web_api.invalidate_mic_device_resolution_cache()
    assert invalidations == ["invalidated", "invalidated"]


def test_cold_vad_cache_discard_does_not_import_pipeline(monkeypatch):
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", None)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)
    monkeypatch.delitem(sys.modules, "src.pipeline", raising=False)

    web_api.discard_vad_cache_without_importing_pipeline()

    assert "src.pipeline" not in sys.modules
    assert web_api._pipeline_vad_cache_discard_pending is True


def test_warm_vad_cache_discard_runs_immediately(monkeypatch):
    discard = MagicMock()
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", discard)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)

    web_api.discard_vad_cache_without_importing_pipeline()

    discard.assert_called_once_with()
    assert web_api._pipeline_vad_cache_discard_pending is False


def test_vad_cache_discard_during_pipeline_import_runs_once(monkeypatch):
    imports_started = threading.Event()
    allow_import = threading.Event()
    discarded: list[str] = []
    failures: list[BaseException] = []

    class _LazyPipeline:
        pass

    fake_pipeline_module = types.ModuleType("src.pipeline")
    fake_pipeline_module.ScriberPipeline = _LazyPipeline
    fake_pipeline_module.invalidate_mic_device_resolution_cache = lambda: None
    fake_pipeline_module._AnalyzerCache = types.SimpleNamespace(discard_vad_cache=lambda: discarded.append("discarded"))
    real_import = builtins.__import__

    def delayed_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "src.pipeline":
            imports_started.set()
            if not allow_import.wait(timeout=2):
                raise TimeoutError("test did not release pipeline import")
            return fake_pipeline_module
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", delayed_import)
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    monkeypatch.setattr(web_api, "_invalidate_mic_device_resolution_cache_impl", None)
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", None)
    monkeypatch.setattr(web_api, "_pipeline_cache_invalidation_pending", False)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)

    def load_pipeline() -> None:
        try:
            web_api._load_scriber_pipeline_runtime()
        except BaseException as exc:  # pragma: no cover - assertion below reports it
            failures.append(exc)

    loader = threading.Thread(target=load_pipeline)
    loader.start()
    assert imports_started.wait(timeout=2)

    web_api.discard_vad_cache_without_importing_pipeline()
    assert web_api._pipeline_vad_cache_discard_pending is True
    allow_import.set()
    loader.join(timeout=2)

    assert not loader.is_alive()
    assert failures == []
    assert discarded == ["discarded"]
    assert web_api._pipeline_vad_cache_discard_pending is False


def test_backend_loop_handler_suppresses_only_windows_proactor_disconnects(monkeypatch):
    monkeypatch.setattr(web_api.os, "name", "nt")
    previous_handler = MagicMock()
    loop = MagicMock()
    handler = web_api._backend_loop_exception_handler(previous_handler)

    handler(
        loop,
        {
            "message": "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
            "exception": ConnectionResetError(10054, "connection reset"),
        },
    )

    previous_handler.assert_not_called()
    loop.default_exception_handler.assert_not_called()


def test_backend_loop_handler_forwards_unrelated_connection_errors(monkeypatch):
    monkeypatch.setattr(web_api.os, "name", "nt")
    previous_handler = MagicMock()
    loop = MagicMock()
    handler = web_api._backend_loop_exception_handler(previous_handler)
    context = {
        "message": "provider request failed",
        "exception": ConnectionResetError(10054, "connection reset"),
    }

    handler(loop, context)

    previous_handler.assert_called_once_with(loop, context)


class _RecoveringFakeMicPrewarmManager(_FakeMicPrewarmManager):
    engine = "rust-wasapi"
    instances: list[_RecoveringFakeMicPrewarmManager] = []

    def __init__(self):
        super().__init__()
        self.health_restart_count = 0
        self.last_health_error = ""

    def ensure_healthy(self, *, reason: str = "watchdog", max_callback_gap_seconds=None) -> bool:
        self.ensure_calls += 1
        self.health_restart_count += 1
        self.last_health_error = "missingPrewarmSession"
        self.active = True
        return True

    def diagnostic_snapshot(self) -> dict:
        snapshot = super().diagnostic_snapshot()
        snapshot.update(
            {
                "healthRestartCount": self.health_restart_count,
                "lastHealthError": self.last_health_error,
                "lastHealthCheckReason": "watchdog" if self.ensure_calls else "",
                "lastHealthCheckActive": self.active,
                "recentEvents": [
                    {
                        "event": "health_restart",
                        "reason": "watchdog",
                        "healthError": self.last_health_error,
                    }
                ]
                if self.health_restart_count
                else [],
            }
        )
        return snapshot


def test_force_process_exit_after_shutdown_is_frozen_tauri_only_by_default(monkeypatch):
    monkeypatch.setenv("SCRIBER_RUNTIME_MODE", "tauri-supervised")
    monkeypatch.delenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN", raising=False)
    monkeypatch.setattr(web_api, "is_frozen", lambda: False)

    assert web_api._should_force_process_exit_after_shutdown() is False

    monkeypatch.setattr(web_api, "is_frozen", lambda: True)
    assert web_api._should_force_process_exit_after_shutdown() is True

    monkeypatch.setenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN", "0")
    assert web_api._should_force_process_exit_after_shutdown() is False

    monkeypatch.setenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN", "1")
    monkeypatch.setenv("SCRIBER_RUNTIME_MODE", "dev")
    monkeypatch.setattr(web_api, "is_frozen", lambda: False)
    assert web_api._should_force_process_exit_after_shutdown() is True


def test_force_process_exit_after_shutdown_timeout_is_bounded(monkeypatch):
    monkeypatch.delenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_SEC", raising=False)
    assert web_api._force_process_exit_after_shutdown_timeout_seconds() == 5.0

    monkeypatch.setenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_SEC", "0.1")
    assert web_api._force_process_exit_after_shutdown_timeout_seconds() == 0.5

    monkeypatch.setenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_SEC", "45")
    assert web_api._force_process_exit_after_shutdown_timeout_seconds() == 30.0

    monkeypatch.setenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_SEC", "2.5")
    assert web_api._force_process_exit_after_shutdown_timeout_seconds() == 2.5


def test_arm_force_process_exit_after_shutdown_starts_daemon_timer(monkeypatch):
    exits: list[int] = []

    class FakeTimer:
        def __init__(self, interval, target):
            self.interval = interval
            self.target = target
            self.daemon = False
            self.started = False

        def start(self):
            self.started = True

        def cancel(self):
            pass

    monkeypatch.setenv("SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_SEC", "1.5")
    monkeypatch.setattr(web_api.threading, "Timer", FakeTimer)
    monkeypatch.setattr(web_api.os, "_exit", lambda code: exits.append(code))

    timer = web_api._arm_force_process_exit_after_shutdown()

    assert timer.interval == 1.5
    assert timer.daemon is True
    assert timer.started is True

    timer.target()
    assert exits == [0]


def test_close_persistence_stores_closes_every_sqlite_owner(monkeypatch):
    ctl = ScriberWebController.__new__(ScriberWebController)
    ctl._job_store = MagicMock()
    ctl._latency_metrics_store = MagicMock()
    close_transcripts = MagicMock()
    monkeypatch.setattr(web_api.db, "_close_all_connections", close_transcripts)

    ctl.close_persistence_stores()

    ctl._job_store.close.assert_called_once_with()
    ctl._latency_metrics_store.close.assert_called_once_with()
    close_transcripts.assert_called_once_with()


@pytest.mark.asyncio
async def test_shutdown_drain_releases_persisted_native_audio_claim(tmp_path):
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "shutdown-audio-admission.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_controller_id = "controller-shutdown"
    ctl._persistent_audio_claim = ctl._audio_admission_store.acquire(
        owner_kind="live_mic",
        owner_id="live-mic-shutdown",
        controller_id=ctl._audio_controller_id,
        ttl_seconds=60,
    )
    ctl._emergency_stop_pipeline = AsyncMock(return_value=True)

    try:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)

        assert ctl._shutting_down is True
        assert ctl._persistent_audio_claim is None
        assert ctl._audio_admission_store.active() is None
        ctl._emergency_stop_pipeline.assert_awaited_once_with(
            session_id="live-mic-shutdown",
            release_audio_claim=False,
        )
    finally:
        ctl.shutdown()
        ctl.close_persistence_stores()


@pytest.mark.asyncio
async def test_shutdown_drain_fails_when_native_audio_stop_is_unconfirmed(tmp_path):
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "shutdown-audio-unconfirmed.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_controller_id = "controller-shutdown-unconfirmed"
    claim = ctl._audio_admission_store.acquire(
        owner_kind="live_mic",
        owner_id="live-mic-shutdown-unconfirmed",
        controller_id=ctl._audio_controller_id,
        ttl_seconds=60,
    )
    ctl._persistent_audio_claim = claim
    ctl._emergency_stop_pipeline = AsyncMock(return_value=False)

    try:
        with pytest.raises(
            RuntimeError,
            match="Graceful shutdown could not confirm native-audio cleanup",
        ):
            await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)

        assert ctl._persistent_audio_claim == claim
        assert ctl._audio_admission_store.active() == claim
        assert ctl._emergency_stop_pipeline.await_count >= 1
    finally:
        ctl._audio_admission_store.release(claim)
        ctl._persistent_audio_claim = None
        ctl.shutdown()
        ctl.close_persistence_stores()


@pytest.mark.asyncio
async def test_cancelled_audio_claim_waits_for_acquire_then_rolls_back(monkeypatch):
    started = threading.Event()
    finish = threading.Event()
    claim = web_api.AudioAdmissionClaim(
        owner_kind="live_mic",
        owner_id="session-cancelled-acquire",
        controller_id="controller-cancelled-acquire",
        state_version=1,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-07-15T00:00:00Z",
    )

    class _BlockingStore:
        def __init__(self):
            self.released: list[web_api.AudioAdmissionClaim] = []

        def acquire(self, **_kwargs):
            started.set()
            assert finish.wait(timeout=1.0)
            return claim

        def release(self, target):
            self.released.append(target)
            return True

    store = _BlockingStore()
    ctl = types.SimpleNamespace(
        _persistent_audio_claim=None,
        _shutting_down=False,
    )
    monkeypatch.setattr(
        web_api,
        "_persistent_audio_admission",
        lambda _controller: (store, "controller-cancelled-acquire"),
    )

    task = asyncio.create_task(
        web_api._claim_persistent_audio(
            ctl,
            owner_kind="live_mic",
            owner_id="session-cancelled-acquire",
            heartbeat=False,
        )
    )
    assert await asyncio.wait_for(asyncio.to_thread(started.wait, 1.0), timeout=1.5)
    task.cancel()
    finish.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert store.released == [claim]
    assert ctl._persistent_audio_claim is None


@pytest.mark.asyncio
async def test_default_live_mic_loss_stops_pipeline_before_releasing_lease():
    timeline: list[str] = []

    class Store:
        def acquire(self, **kwargs):
            return web_api.AudioAdmissionClaim(
                owner_kind=kwargs["owner_kind"],
                owner_id=kwargs["owner_id"],
                controller_id=kwargs["controller_id"],
                state_version=1,
                lease_expires_at="2099-01-01T00:00:00Z",
                updated_at="2026-08-14T00:00:00Z",
            )

        def release(self, _claim):
            timeline.append("lease_release")
            return True

    async def emergency_stop(*, session_id, release_audio_claim=True):
        assert session_id == "live-loss"
        assert release_audio_claim is False
        timeline.append("pipeline_stop")
        return True

    controller = types.SimpleNamespace(
        _audio_admission_store=Store(),
        _audio_controller_id="controller-live-loss",
        _persistent_audio_claim=None,
        _shutting_down=False,
        _emergency_stop_pipeline=emergency_stop,
    )
    owner = web_api._audio_admission_owner(controller)
    claim = await owner.acquire(
        owner_kind="live_mic",
        owner_id="live-loss",
        heartbeat=False,
    )

    await owner.note_loss(claim, reason="superseded")

    assert timeline == ["pipeline_stop", "lease_release"]
    assert controller._persistent_audio_claim is None


@pytest.mark.asyncio
async def test_default_live_mic_loss_retains_lease_when_pipeline_stop_is_unconfirmed():
    released = []

    class Store:
        def acquire(self, **kwargs):
            return web_api.AudioAdmissionClaim(
                owner_kind=kwargs["owner_kind"],
                owner_id=kwargs["owner_id"],
                controller_id=kwargs["controller_id"],
                state_version=1,
                lease_expires_at="2099-01-01T00:00:00Z",
                updated_at="2026-08-14T00:00:00Z",
            )

        def release(self, claim):
            released.append(claim)
            return True

    async def unconfirmed_stop(**_kwargs):
        return False

    controller = types.SimpleNamespace(
        _audio_admission_store=Store(),
        _audio_controller_id="controller-live-unconfirmed",
        _persistent_audio_claim=None,
        _shutting_down=False,
        _emergency_stop_pipeline=unconfirmed_stop,
    )
    owner = web_api._audio_admission_owner(controller)
    owner.loss_retry_seconds = 0
    claim = await owner.acquire(
        owner_kind="live_mic",
        owner_id="live-unconfirmed",
        heartbeat=False,
    )

    with pytest.raises(RuntimeError, match="not confirmed"):
        await owner.note_loss(claim, reason="superseded")

    assert released == []
    assert controller._persistent_audio_claim == claim


@pytest.mark.asyncio
async def test_claim_persistent_audio_passes_generation_loss_handler(monkeypatch):
    captured = {}
    claim = object()

    class Owner:
        async def acquire(self, **kwargs):
            captured.update(kwargs)
            return claim

    async def loss_handler(_claim, _reason):
        return None

    monkeypatch.setattr(web_api, "_audio_admission_owner", lambda _controller: Owner())

    result = await web_api._claim_persistent_audio(
        object(),
        owner_kind="device_test",
        owner_id="probe",
        heartbeat=True,
        loss_handler=loss_handler,
    )

    assert result is claim
    assert captured == {
        "owner_kind": "device_test",
        "owner_id": "probe",
        "heartbeat": True,
        "loss_handler": loss_handler,
    }


@pytest.mark.asyncio
async def test_audio_heartbeat_adopts_concurrent_pending_to_meeting_transfer(monkeypatch, tmp_path):
    ctl = ScriberWebController.__new__(ScriberWebController)
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "heartbeat-transfer.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_controller_id = "controller-transfer"
    pending = ctl._audio_admission_store.acquire(
        owner_kind="meeting",
        owner_id="pending-transfer",
        controller_id=ctl._audio_controller_id,
        ttl_seconds=60,
    )
    transferred = ctl._audio_admission_store.transfer(pending, owner_id="meeting-transfer")
    ctl._persistent_audio_claim = pending
    sleep_calls = 0

    async def one_heartbeat_then_cancel(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(web_api.asyncio, "sleep", one_heartbeat_then_cancel)

    with pytest.raises(asyncio.CancelledError):
        await web_api._audio_admission_owner(ctl).run_heartbeat()

    assert ctl._persistent_audio_claim == transferred


@pytest.mark.asyncio
async def test_live_mic_heartbeat_fails_closed_after_repeated_renewal_errors(monkeypatch):
    claim = web_api.AudioAdmissionClaim(
        owner_kind="live_mic",
        owner_id="session-heartbeat",
        controller_id="controller-heartbeat",
        state_version=1,
        lease_expires_at="2026-07-12T10:01:00Z",
        updated_at="2026-07-12T10:00:00Z",
    )

    class BrokenStore:
        def renew(self, *_args, **_kwargs):
            raise OSError("database unavailable")

        @staticmethod
        def release(_claim):
            return True

    ctl = ScriberWebController.__new__(ScriberWebController)
    ctl._audio_admission_store = BrokenStore()
    ctl._audio_controller_id = claim.controller_id
    ctl._persistent_audio_claim = claim
    ctl._emergency_stop_pipeline = AsyncMock(return_value=True)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(web_api.asyncio, "sleep", no_wait)

    await web_api._audio_admission_owner(ctl).run_heartbeat()

    assert ctl._persistent_audio_claim is None
    ctl._emergency_stop_pipeline.assert_awaited_once_with(
        session_id="session-heartbeat",
        release_audio_claim=False,
    )


class _RunServerControllerStub:
    def __init__(self):
        self.events: list[str] = []

    def register_hotkeys(self):
        self.events.append("register_hotkeys")

    def begin_shutdown(self):
        self.events.append("begin_shutdown")

    async def stop_listening(self):
        self.events.append("stop_listening")

    async def drain_background_tasks_for_shutdown(self):
        self.events.append("drain")
        return 0

    def shutdown(self):
        self.events.append("shutdown")

    def close_persistence_stores(self):
        self.events.append("close_persistence")


@pytest.mark.asyncio
async def test_run_server_cleans_up_when_listener_start_fails(monkeypatch):
    controller = _RunServerControllerStub()
    monkeypatch.setattr(web_api, "ScriberWebController", lambda _loop: controller)
    monkeypatch.setattr(web_api, "_should_force_process_exit_after_shutdown", lambda: False)
    monkeypatch.setattr(web_api.web.TCPSite, "start", AsyncMock(side_effect=OSError("port busy")))

    with pytest.raises(OSError, match="port busy"):
        await web_api.run_server("127.0.0.1", 0)

    assert "register_hotkeys" not in controller.events
    assert controller.events == [
        "begin_shutdown",
        "stop_listening",
        "drain",
        "shutdown",
        "close_persistence",
    ]


@pytest.mark.asyncio
async def test_run_server_cancellation_restores_signals_and_cleans_up(monkeypatch):
    controller = _RunServerControllerStub()
    background_started = asyncio.Event()
    signal_calls: list[tuple[int, object]] = []
    previous_handlers: dict[int, object] = {}

    async def _blocking_background_init(_controller):
        background_started.set()
        await asyncio.Event().wait()

    def _getsignal(sig):
        return previous_handlers.setdefault(int(sig), object())

    def _signal(sig, handler):
        signal_calls.append((int(sig), handler))

    monkeypatch.setattr(web_api, "ScriberWebController", lambda _loop: controller)
    monkeypatch.setattr(web_api, "_should_force_process_exit_after_shutdown", lambda: False)
    monkeypatch.setattr(web_api, "_background_init", _blocking_background_init)
    monkeypatch.setattr(web_api.signal, "getsignal", _getsignal)
    monkeypatch.setattr(web_api.signal, "signal", _signal)
    monkeypatch.setattr(web_api.web.TCPSite, "start", AsyncMock())
    monkeypatch.setattr(web_api.web.TCPSite, "stop", AsyncMock())

    task = asyncio.create_task(web_api.run_server("127.0.0.1", 0))
    await asyncio.wait_for(background_started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert controller.events == [
        "register_hotkeys",
        "begin_shutdown",
        "stop_listening",
        "drain",
        "shutdown",
        "close_persistence",
    ]
    for sig_value, previous_handler in previous_handlers.items():
        assert (sig_value, previous_handler) in signal_calls


def _install_fake_sounddevice_module(
    monkeypatch: pytest.MonkeyPatch,
    *,
    devices: list[dict[str, object]],
    hostapis: list[dict[str, object]],
    default_input: int = 0,
) -> types.SimpleNamespace:
    module = types.SimpleNamespace()
    module.default = types.SimpleNamespace(device=(default_input, None), hostapi=0)

    def query_devices(device=None, kind=None):
        if device is None and kind is None:
            return devices
        idx = default_input if device is None else int(device)
        if idx < 0 or idx >= len(devices):
            raise ValueError("invalid device index")
        return devices[idx]

    module.query_devices = query_devices
    module.query_hostapis = lambda: hostapis
    module.check_input_settings = lambda **_kwargs: None
    monkeypatch.setitem(sys.modules, "sounddevice", module)
    return module


async def _wait_for_prewarm_task(ctl: ScriberWebController) -> None:
    for _ in range(100):
        task = ctl._mic_prewarm_task
        if task is None:
            return
        if task.done():
            await asyncio.sleep(0)
            return
        await asyncio.sleep(0.01)
    raise AssertionError("mic prewarm task did not finish")


def _make_record(session_id: str) -> TranscriptRecord:
    rec = TranscriptRecord(
        id=session_id,
        title="Live Mic",
        date="Today",
        duration="00:00",
        status="recording",
        type="mic",
        language="en",
    )
    rec.start()
    return rec


def test_transcript_record_buffers_final_segments_until_content_read():
    rec = _make_record("buffered-session")

    rec.append_final_text("first")
    rec.append_final_text("second")
    rec.append_final_text("third")

    assert rec.content == "first"
    assert rec._pending_content_segments == ["second", "third"]
    assert rec.content_text() == "first\n\nsecond\n\nthird"
    assert rec._pending_content_segments == []


def test_live_preview_stops_reading_after_first_overflow_word(monkeypatch):
    rec = _make_record("preview")
    first = " ".join(str(i) for i in range(16))
    rec.append_final_text(first)
    assert rec.to_public(include_content=False)["preview"] == first
    rec.append_final_text("17")
    with monkeypatch.context() as patch:
        patch.setattr(rec, "_extend_preview", lambda _: pytest.fail("preview is already full"))
        assert not rec.append_final_text(" 17 ")
        assert not rec.append_final_text("   ")
        assert rec.append_final_text("18")
        assert rec.to_public(include_content=False)["preview"] == first + "..."
        assert rec.content == first
        assert rec.content_text() == first + "\n\n17\n\n18"

    rec.replace_content("new\n\tpreview")
    assert rec.to_public(include_content=False)["preview"] == "new preview"


def test_audio_diagnostics_silence_requires_no_pipecat_vad_speech():
    quiet = {
        "audioLevelSampleCount": 8,
        "maxObservedRms": 0.0001,
        "speechObserved": False,
        "pipecatVad": {
            "enabled": True,
            "audioFrameCount": 80,
            "speechObserved": False,
            "speechStartedCount": 0,
        },
    }
    noisy_fan = {
        "audioLevelSampleCount": 12,
        "maxObservedRms": 0.03,
        "speechObserved": True,
        "pipecatVad": {
            "enabled": True,
            "audioFrameCount": 120,
            "speechObserved": False,
            "speechStartedCount": 0,
        },
    }
    no_vad_frames = {
        **quiet,
        "pipecatVad": {
            "enabled": True,
            "audioFrameCount": 0,
            "speechObserved": False,
            "speechStartedCount": 0,
        },
    }
    speech = {
        **quiet,
        "pipecatVad": {"enabled": True, "audioFrameCount": 80, "speechObserved": True, "speechStartedCount": 1},
    }

    assert web_api._audio_diagnostics_indicate_silence(quiet) is True
    assert web_api._audio_diagnostics_have_pipecat_vad_silence(quiet) is True
    assert web_api._audio_diagnostics_indicate_silence(noisy_fan) is True
    assert web_api._audio_diagnostics_have_pipecat_vad_silence(noisy_fan) is True
    assert web_api._audio_diagnostics_indicate_silence(no_vad_frames) is False
    assert web_api._audio_diagnostics_have_pipecat_vad_silence(no_vad_frames) is False
    assert web_api._audio_diagnostics_indicate_silence(speech) is False
    assert web_api._audio_diagnostics_have_pipecat_vad_silence({**quiet, "pipecatVad": None}) is False


def test_segmented_live_providers_use_async_finalization_timeout(monkeypatch):
    monkeypatch.setattr(web_api.Config, "SONIOX_MODE", "realtime")

    for service_name in (
        "elevenlabs",
        "groq",
        "mistral",
        "modulate_async",
        "openai",
    ):
        assert web_api._live_pipeline_uses_async_finalization(types.SimpleNamespace(service_name=service_name)) is True

    assert web_api._live_pipeline_uses_async_finalization(types.SimpleNamespace(service_name="soniox")) is False


@pytest.mark.asyncio
async def test_long_dictation_stop_budget_grows_for_whole_recording_uploads(monkeypatch):
    monkeypatch.delenv("SCRIBER_LIVE_MIC_ASYNC_STOP_TIMEOUT_SEC", raising=False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    def budget(service_name: str, elapsed_seconds: float) -> float | None:
        record = _make_record(f"{service_name}-{elapsed_seconds}")
        record._started_at_monotonic = time.monotonic() - elapsed_seconds
        return ctl._live_mic_stop_timeout_seconds(
            current=record,
            async_finalization=True,
            quiet_recording=False,
            service_name=service_name,
        )

    # Short dictation keeps its proportional budget.
    assert budget("azure_mai", 30) == pytest.approx(18.5, abs=0.5)
    # A 20-minute dictation is uploaded and transcribed as a whole after stop;
    # the former 90-second ceiling cancelled it and discarded the recording.
    assert budget("azure_mai", 1200) == pytest.approx(428, abs=1)
    assert budget("gemini_stt", 3600) == 600.0
    # Realtime streams finalize only their last utterance.
    assert budget("openai", 1200) == 90.0

    ctl.shutdown()


@pytest.mark.asyncio
async def test_local_onnx_stop_budget_covers_inference_of_the_whole_dictation(monkeypatch, failed_session_database):
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", "parakeet-primeline")
    ctl = ScriberWebController(asyncio.get_running_loop())

    def budget(elapsed_seconds: float, *, quiet: bool = False, model: str | None = None) -> float | None:
        record = _make_record(f"onnx-{elapsed_seconds}-{quiet}")
        record._started_at_monotonic = time.monotonic() - elapsed_seconds
        return ctl._live_mic_stop_timeout_seconds(
            current=record,
            async_finalization=web_api._live_pipeline_uses_async_finalization(
                types.SimpleNamespace(service_name="onnx_local")
            ),
            quiet_recording=quiet,
            service_name="onnx_local",
            local_model=model,
        )

    # The buffered recording is transcribed on this machine after stop. A fixed
    # 30-second pipeline deadline failed long dictations and discarded them.
    assert budget(20) == 30.0
    assert budget(20, quiet=True) == 30.0
    assert budget(600) == pytest.approx(218, abs=1)
    assert budget(3600) == 600.0

    # The larger CPU decoder shares one session with file imports. Use the
    # actual armed model even if Settings changes before the stop command.
    assert budget(3, model="cohere-transcribe-2") == 45.0
    assert budget(180, model="cohere-transcribe-2") == pytest.approx(210, abs=1)
    assert budget(3600, model="cohere-transcribe-2") == 600.0
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", "cohere-transcribe-2")
    assert budget(180, model="parakeet-primeline") == pytest.approx(71, abs=1)
    assert budget(180) == pytest.approx(210, abs=1)

    ctl.shutdown()


@pytest.mark.asyncio
async def test_stop_listening_when_idle_is_noop(monkeypatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        save_mock = AsyncMock()
        history_mock = AsyncMock()
        monkeypatch.setattr(ctl, "_save_transcript_to_db_async", save_mock)
        monkeypatch.setattr(ctl, "_broadcast_history_updated", history_mock)

        stop_error = await ctl.stop_listening()

        assert stop_error is None
        assert ctl._is_listening is False
        assert ctl._is_stopping is False
        assert ctl.get_state()["recordingState"] == "idle"
        save_mock.assert_not_awaited()
        history_mock.assert_not_awaited()
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_stop_listening_skips_provider_finalization_for_silent_async_recording(monkeypatch):
    class _SilentPipeline:
        service_name = "soniox_async"

        def __init__(self):
            self.cancel_silent_called = False
            self.stop_called = False

        def audio_diagnostics(self):
            return {
                "audioLevelSampleCount": 8,
                "maxObservedRms": 0.03,
                "speechObserved": True,
                "pipecatVad": {
                    "enabled": True,
                    "audioFrameCount": 80,
                    "speechObserved": False,
                    "speechStartedCount": 0,
                },
            }

        async def cancel_silent_recording(self):
            self.cancel_silent_called = True

        async def stop(self, **_kwargs):
            self.stop_called = True

    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    session_id = "silent-session"
    record = _make_record(session_id)
    pipeline = _SilentPipeline()
    broadcasts: list[dict] = []

    ctl._is_listening = True
    ctl._pipeline = pipeline
    ctl._pipeline_task = None
    ctl._current = record
    ctl._session_id = session_id
    ctl._active_provider = "soniox_async"
    ctl._set_recording_state(web_api.RecordingState.INITIALIZING, context="test")
    ctl._set_recording_state(web_api.RecordingState.RECORDING, context="test")

    async def _capture_broadcast(payload):
        broadcasts.append(payload)

    monkeypatch.setattr(ctl, "broadcast", AsyncMock(side_effect=_capture_broadcast))
    monkeypatch.setattr(ctl, "_save_transcript_to_db_async", AsyncMock())
    monkeypatch.setattr(ctl, "_broadcast_history_updated", AsyncMock())
    monkeypatch.setattr(ctl, "_hide_recording_overlay_async", lambda **_kwargs: None)
    monkeypatch.setattr(
        ctl,
        "_show_transcribing_overlay_async",
        lambda: (_ for _ in ()).throw(AssertionError("transcribing overlay should not be shown")),
    )
    monkeypatch.setattr(ctl, "_resume_idle_mic_prewarm_after_capture", lambda: None)

    await ctl.stop_listening()

    assert pipeline.cancel_silent_called is True
    assert pipeline.stop_called is False
    assert record.status == "completed"
    assert all(payload.get("type") != "transcribing" for payload in broadcasts)


@pytest.mark.asyncio
async def test_stop_listening_finalizes_provider_when_audible_audio_was_seen(monkeypatch):
    class _AudiblePipeline:
        service_name = "soniox_async"

        def __init__(self):
            self.cancel_silent_called = False
            self.stop_called = False
            self.timeout_secs = None

        def audio_diagnostics(self):
            return {
                "audioLevelSampleCount": 8,
                "maxObservedRms": 0.03,
                "speechObserved": True,
                "pipecatVad": {
                    "enabled": True,
                    "audioFrameCount": 80,
                    "speechObserved": False,
                    "speechStartedCount": 0,
                },
            }

        async def cancel_silent_recording(self):
            self.cancel_silent_called = True

        async def stop(self, **kwargs):
            self.stop_called = True
            self.timeout_secs = kwargs.get("timeout_secs")

    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    session_id = "audible-session"
    record = _make_record(session_id)
    pipeline = _AudiblePipeline()
    broadcasts: list[dict] = []
    transcribing_overlay_calls: list[dict] = []

    ctl._is_listening = True
    ctl._pipeline = pipeline
    ctl._pipeline_task = None
    ctl._current = record
    ctl._session_id = session_id
    ctl._active_provider = "soniox_async"
    ctl._start_hot_path_tracer(session_id)
    ctl._mark_hot_path(session_id, "first_audio_frame")
    ctl._mark_hot_path(session_id, "first_audible_audio_frame")
    ctl._set_recording_state(web_api.RecordingState.INITIALIZING, context="test")
    ctl._set_recording_state(web_api.RecordingState.RECORDING, context="test")

    async def _capture_broadcast(payload):
        broadcasts.append(payload)

    monkeypatch.setattr(ctl, "broadcast", AsyncMock(side_effect=_capture_broadcast))
    monkeypatch.setattr(ctl, "_save_transcript_to_db_async", AsyncMock())
    monkeypatch.setattr(ctl, "_broadcast_history_updated", AsyncMock())
    monkeypatch.setattr(ctl, "_hide_recording_overlay_async", lambda **_kwargs: None)
    monkeypatch.setattr(
        ctl,
        "_show_transcribing_overlay_async",
        lambda **kwargs: transcribing_overlay_calls.append(kwargs),
    )
    monkeypatch.setattr(ctl, "_resume_idle_mic_prewarm_after_capture", lambda: None)

    await ctl.stop_listening()

    assert pipeline.cancel_silent_called is False
    assert pipeline.stop_called is True
    assert pipeline.timeout_secs is not None
    assert pipeline.timeout_secs > 4.0
    assert transcribing_overlay_calls == [{"session_id": session_id}]
    assert any(payload.get("type") == "transcribing" for payload in broadcasts)
    assert record.status == "completed"


@pytest.mark.asyncio
async def test_stop_listening_soniox_realtime_keeps_transcribing_hidden(monkeypatch):
    monkeypatch.setattr(web_api.Config, "SONIOX_MODE", "realtime")

    class _RealtimePipeline:
        service_name = "soniox"

        def __init__(self):
            self.stop_called = False

        def audio_diagnostics(self):
            return {
                "audioLevelSampleCount": 8,
                "maxObservedRms": 0.03,
                "speechObserved": True,
            }

        async def stop(self, **_kwargs):
            self.stop_called = True

    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    session_id = "soniox-rt-session"
    record = _make_record(session_id)
    pipeline = _RealtimePipeline()
    broadcasts: list[dict] = []
    hidden_overlay_calls: list[dict] = []

    ctl._is_listening = True
    ctl._pipeline = pipeline
    ctl._pipeline_task = None
    ctl._current = record
    ctl._session_id = session_id
    ctl._active_provider = "soniox"
    ctl._set_recording_state(web_api.RecordingState.INITIALIZING, context="test")
    ctl._set_recording_state(web_api.RecordingState.RECORDING, context="test")

    async def _capture_broadcast(payload):
        broadcasts.append(payload)

    monkeypatch.setattr(ctl, "broadcast", AsyncMock(side_effect=_capture_broadcast))
    monkeypatch.setattr(ctl, "_save_transcript_to_db_async", AsyncMock())
    monkeypatch.setattr(ctl, "_broadcast_history_updated", AsyncMock())
    monkeypatch.setattr(
        ctl,
        "_hide_recording_overlay_async",
        lambda **kwargs: hidden_overlay_calls.append(kwargs),
    )
    monkeypatch.setattr(
        ctl,
        "_show_transcribing_overlay_async",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("normal Soniox realtime stop must not show transcribing overlay")
        ),
    )
    monkeypatch.setattr(ctl, "_resume_idle_mic_prewarm_after_capture", lambda: None)

    await ctl.stop_listening()

    assert pipeline.stop_called is True
    assert any(call == {"session_id": session_id} for call in hidden_overlay_calls)
    assert all(payload.get("type") != "transcribing" for payload in broadcasts)
    assert all(payload.get("transcribing") is not True for payload in broadcasts)
    assert record.status == "completed"


@pytest.mark.asyncio
async def test_render_transcript_export_async_runs_renderer(monkeypatch):
    labels = {
        "date": "Datum",
        "duration": "Dauer",
        "summary": "Zusammenfassung",
        "transcript": "Transkript",
    }

    def fake_render(**kwargs):
        assert kwargs["export_format"] == "pdf"
        assert kwargs["title"] == "Title"
        assert kwargs["summary_format"] == "html"
        assert kwargs["document_labels"] == labels
        return b"pdf", "application/pdf", "pdf"

    monkeypatch.setattr(web_api, "_render_transcript_export", fake_render)

    data, content_type, ext = await web_api._render_transcript_export_async(
        export_format="pdf",
        title="Title",
        content="Body",
        summary="Summary",
        summary_format="html",
        date="Today",
        duration="00:01",
        document_labels=labels,
    )

    assert data == b"pdf"
    assert content_type == "application/pdf"
    assert ext == "pdf"


@pytest.mark.asyncio
async def test_create_app_serializes_transcript_and_meeting_document_exports(monkeypatch):
    from src.api.meeting_artifact_routes import (
        APP_MEETING_ARTIFACT_ROUTES,
        MeetingDocumentRenderCommand,
    )
    from src.api.transcript_routes import (
        APP_TRANSCRIPT_SERVICE,
        TranscriptDocumentRenderCommand,
    )

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    active = 0
    peak_active = 0
    entered_formats: list[str] = []

    async def controlled_render(**kwargs):
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        entered_formats.append(kwargs["export_format"])
        try:
            if len(entered_formats) == 1:
                first_entered.set()
                await release_first.wait()
            return b"document", "application/octet-stream", kwargs["export_format"]
        finally:
            active -= 1

    monkeypatch.setattr(web_api, "_render_transcript_export_async", controlled_render)
    controller = object.__new__(ScriberWebController)
    controller._meeting_store = object()
    app = web_api.create_app(controller)
    transcript_renderer = app[APP_TRANSCRIPT_SERVICE].renderer
    meeting_renderer = app[APP_MEETING_ARTIFACT_ROUTES].deps().renderer

    transcript_task = asyncio.create_task(
        transcript_renderer.render(
            TranscriptDocumentRenderCommand(
                export_format="pdf",
                title="Transcript",
                content="Body",
                summary="Summary",
                summary_format="markdown",
                date="Today",
                duration="00:01",
            )
        )
    )
    await asyncio.wait_for(first_entered.wait(), timeout=1.0)
    meeting_task = asyncio.create_task(
        meeting_renderer.render(
            MeetingDocumentRenderCommand(
                export_format="docx",
                title="Meeting",
                content="Body",
                summary="Summary",
                date="Today",
                duration="00:01",
                document_labels={},
            )
        )
    )
    await asyncio.sleep(0)

    assert entered_formats == ["pdf"]
    assert not meeting_task.done()

    release_first.set()
    await asyncio.gather(transcript_task, meeting_task)

    assert entered_formats == ["pdf", "docx"]
    assert peak_active == 1


@pytest.mark.asyncio
async def test_cancelled_document_export_holds_gate_until_worker_finishes(monkeypatch):
    from src.api.meeting_artifact_routes import (
        APP_MEETING_ARTIFACT_ROUTES,
        MeetingDocumentRenderCommand,
    )
    from src.api.transcript_routes import (
        APP_TRANSCRIPT_SERVICE,
        TranscriptDocumentRenderCommand,
    )

    first_worker_started = threading.Event()
    finish_first_worker = threading.Event()
    second_worker_started = threading.Event()
    call_lock = threading.Lock()
    call_count = 0

    def controlled_render(**kwargs):
        nonlocal call_count
        with call_lock:
            call_count += 1
            call_index = call_count
        if call_index == 1:
            first_worker_started.set()
            assert finish_first_worker.wait(timeout=2.0)
        else:
            second_worker_started.set()
        return b"document", "application/octet-stream", kwargs["export_format"]

    monkeypatch.setattr(web_api, "_render_transcript_export", controlled_render)
    controller = object.__new__(ScriberWebController)
    controller._meeting_store = object()
    app = web_api.create_app(controller)
    transcript_renderer = app[APP_TRANSCRIPT_SERVICE].renderer
    meeting_renderer = app[APP_MEETING_ARTIFACT_ROUTES].deps().renderer
    transcript_task = asyncio.create_task(
        transcript_renderer.render(
            TranscriptDocumentRenderCommand(
                export_format="pdf",
                title="Transcript",
                content="Body",
                summary="Summary",
                summary_format="markdown",
                date="Today",
                duration="00:01",
            )
        )
    )
    meeting_task = None
    try:
        assert await asyncio.to_thread(first_worker_started.wait, 1.0)
        transcript_task.cancel()
        await asyncio.sleep(0)
        meeting_task = asyncio.create_task(
            meeting_renderer.render(
                MeetingDocumentRenderCommand(
                    export_format="docx",
                    title="Meeting",
                    content="Body",
                    summary="Summary",
                    date="Today",
                    duration="00:01",
                    document_labels={},
                )
            )
        )

        assert not await asyncio.to_thread(second_worker_started.wait, 0.1)
        assert not transcript_task.done()

        finish_first_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await transcript_task
        assert await asyncio.to_thread(second_worker_started.wait, 1.0)
        assert await meeting_task == (b"document", "application/octet-stream", "docx")
    finally:
        finish_first_worker.set()
        await asyncio.gather(
            transcript_task,
            *(task for task in (meeting_task,) if task is not None),
            return_exceptions=True,
        )


@pytest.mark.parametrize(
    ("export_format", "expected_type", "expected_ext"),
    [
        ("pdf", "application/pdf", "pdf"),
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "docx",
        ),
    ],
)
def test_render_transcript_export_passes_localized_labels_to_document_renderer(
    monkeypatch, export_format, expected_type, expected_ext
):
    from src import export as export_module

    labels = {
        "date": "Datum",
        "duration": "Dauer",
        "summary": "Zusammenfassung",
        "transcript": "Transkript",
    }
    captured = {}

    def fake_document_renderer(**kwargs):
        captured.update(kwargs)
        return b"localized-document"

    monkeypatch.setattr(export_module, f"export_to_{export_format}", fake_document_renderer)
    payload, content_type, extension = web_api._render_transcript_export(
        export_format=export_format,
        title="Besprechung",
        content="Transkriptinhalt",
        summary="Zusammenfassungstext",
        date="Heute",
        duration="00:01",
        document_labels=labels,
    )

    assert payload == b"localized-document"
    assert content_type == expected_type
    assert extension == expected_ext
    assert captured["labels"] == labels
    assert captured["summary_format"] == "markdown"


def test_attachment_content_disposition_supports_unicode_safely():
    header = web_api._attachment_content_disposition('会议 "notes"\r\n.pdf')

    assert "\r" not in header
    assert "\n" not in header
    assert 'filename="notes.pdf"' in header
    assert "filename*=UTF-8''" in header
    assert "%E4%BC%9A%E8%AE%AE" in header

    unicode_only_header = web_api._attachment_content_disposition("会议.pdf")
    assert 'filename="download.pdf"' in unicode_only_header


@pytest.mark.asyncio
async def test_startup_prompt_migration_persists_json_without_rewriting_env(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    # Repointing _DB_PATH is not enough on its own: connections are memoised per
    # thread, so a worker that already opened the shared database keeps reading
    # it. That is the ordering this test has to survive -- the durable Voice
    # Library gate is authoritative over Config at startup, and a stale opted-in
    # flag makes the constructor schedule a second, full persist that supersedes
    # the JSON-only migration under test.
    web_api.db._close_all_connections()
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "lifecycle.db")
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "0")
    monkeypatch.setattr(web_api.Config, "VOICEPRINT_LIBRARY_OPT_IN", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "json_settings_migration_pending",
        MagicMock(return_value=True),
    )
    json_persist = MagicMock()
    full_persist = MagicMock()
    monkeypatch.setattr(web_api.Config, "persist_json_settings", json_persist)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", full_persist)

    ctl = ScriberWebController(asyncio.get_running_loop())
    task = ctl._settings_persist_task
    assert task is not None
    await task

    json_persist.assert_called_once_with()
    full_persist.assert_not_called()
    assert ctl._settings_persist_pending is False
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_debounces_env_persistence(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    # Expire the selected timer explicitly so a busy CI thread pool cannot
    # turn a coalescing assertion into an 80 ms scheduling race.
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    persist_mock = MagicMock()
    monkeypatch.setattr(web_api.Config, "persist_settings_files", persist_mock)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    await ctl.update_settings({"language": "en"})
    first_timer = ctl._settings_persist_handle
    assert first_timer is not None
    await ctl.update_settings({"customVocab": "alpha beta"})

    assert persist_mock.call_count == 0
    assert first_timer.cancelled()
    selected_timer = ctl._settings_persist_handle
    assert selected_timer is not None and selected_timer is not first_timer

    selected_timer.cancel()
    ctl._start_settings_persist_flush(ctl._settings_persist_generation)
    task = ctl._settings_persist_task
    assert task is not None
    await asyncio.wait_for(task, timeout=5)

    assert persist_mock.call_count == 1
    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_persistence_retries_after_transient_write_failure(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "0")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_RETRY_SEC", "0.05")
    persist_mock = MagicMock(side_effect=[OSError("disk temporarily busy"), None])
    monkeypatch.setattr(web_api.Config, "persist_settings_files", persist_mock)
    ctl = ScriberWebController(asyncio.get_running_loop())

    await ctl.update_settings({"language": "en"})

    async def _wait_for_retry() -> None:
        while persist_mock.call_count < 2:
            await asyncio.sleep(0.01)

    await asyncio.wait_for(_wait_for_retry(), timeout=1)
    assert ctl._settings_persist_pending is False
    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_persistence_failure_remains_pending_for_shutdown(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "0")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_RETRY_SEC", "60")
    persist_mock = MagicMock(side_effect=[OSError("disk temporarily busy"), None])
    monkeypatch.setattr(web_api.Config, "persist_settings_files", persist_mock)
    ctl = ScriberWebController(asyncio.get_running_loop())

    await ctl.update_settings({"language": "de"})
    task = ctl._settings_persist_task
    assert task is not None
    await asyncio.gather(task, return_exceptions=True)
    assert ctl._settings_persist_pending is True

    ctl.shutdown()

    assert persist_mock.call_count == 2
    assert ctl._settings_persist_pending is False


@pytest.mark.asyncio
async def test_device_change_bursts_are_coalesced_and_handler_failures_are_consumed(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    ctl = ScriberWebController(asyncio.get_running_loop())
    handled: list[list[dict[str, str]]] = []

    async def _handle(devices: list[dict[str, str]], *, reason: str = "") -> None:
        handled.append(devices)
        if len(handled) == 1:
            raise RuntimeError("synthetic hotplug failure")

    monkeypatch.setattr(ctl, "_handle_devices_changed", _handle)

    ctl._on_devices_changed([{"deviceId": "first"}])
    ctl._on_devices_changed([{"deviceId": "second"}])
    ctl._on_devices_changed([{"deviceId": "latest"}])
    await asyncio.sleep(0.05)

    assert handled == [[{"deviceId": "latest"}]]
    assert ctl._device_change_task is None


@pytest.mark.asyncio
async def test_favorite_restore_reconciles_inflight_prewarm_route_before_hotkey(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True)
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "old-index")
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "Favorite")
    monkeypatch.setenv("SCRIBER_MIC_DEVICE", "old-index")
    monkeypatch.setattr(web_api, "devices_contain_name", lambda *_args: (True, "new-index", "Favorite"))
    ctl = ScriberWebController.__new__(ScriberWebController)
    ctl._is_listening = False
    ctl._is_stopping = False
    ctl._meeting_store = types.SimpleNamespace(active=lambda: None)
    ctl._mic_prewarm = _FakeMicPrewarmManager()
    ctl._start_mic_watchdog = MagicMock()
    ctl.broadcast = AsyncMock()

    # A still-starting native prewarm has no published ID yet. The route change
    # must nevertheless reach the manager's invalidation/join boundary.
    assert ctl._mic_prewarm.is_active is False
    await ctl._handle_devices_changed([], reason="device_added")
    assert ctl._mic_prewarm.stop_reasons == ["settings_route_changed"]
    assert web_api.Config.MIC_DEVICE == "new-index"

    # Repeating the same inventory is not a reason to discard a healthy stream.
    await ctl._handle_devices_changed([], reason="poll")
    assert ctl._mic_prewarm.stop_reasons == ["settings_route_changed"]


@pytest.mark.asyncio
async def test_route_restart_cancellation_waits_for_native_worker(monkeypatch):
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True)
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def restart():
        entered.set()
        assert release.wait(timeout=2)
        completed.set()
        return True

    ctl = ScriberWebController.__new__(ScriberWebController)
    ctl._is_listening = False
    ctl._is_stopping = False
    ctl._meeting_store = types.SimpleNamespace(active=lambda: None)
    ctl._mic_prewarm = types.SimpleNamespace(restart_for_route_change=restart)
    ctl._start_mic_watchdog = MagicMock()
    task = asyncio.create_task(ctl._sync_idle_mic_prewarm_after_settings(force_route_restart=True))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert task.done() is False
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert completed.is_set()


@pytest.mark.asyncio
async def test_meeting_device_change_policy_pauses_missing_explicit_and_reconnects_default(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    ctl = ScriberWebController(asyncio.get_running_loop())
    calls: list[tuple[str, bool]] = []
    meeting = {
        "id": "meeting-device-policy",
        "state": "recording",
        "captureMetadata": {
            "deviceSelection": {
                "microphoneMode": "explicit",
                "microphoneDeviceId": "usb-selected",
            }
        },
    }
    monkeypatch.setattr(ctl._meeting_store, "active", lambda: meeting)

    async def reconnect(_meeting, *, reason: str, auto_resume: bool):
        calls.append((reason, auto_resume))

    monkeypatch.setattr(ctl, "_reconnect_meeting_after_device_change", reconnect)
    monkeypatch.setattr(ctl, "broadcast", AsyncMock())
    monkeypatch.setattr(ctl, "_sync_idle_mic_prewarm_after_settings", AsyncMock())

    await ctl._handle_devices_changed([{"deviceId": "different-device", "label": "Other"}], reason="device_removed")
    meeting["captureMetadata"]["deviceSelection"] = {"microphoneMode": "default"}
    await ctl._handle_devices_changed(
        [{"deviceId": "new-default", "label": "Default"}],
        reason="native_default_device_changed",
    )

    assert calls == [
        ("selected-device-removed", False),
        ("default-device-changed", True),
    ]
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_rejects_oversized_text_before_mutation(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "HOTKEY", "ctrl+alt+space")
    monkeypatch.setattr(web_api.Config, "CUSTOM_VOCAB", "existing")
    ctl = ScriberWebController(asyncio.get_running_loop())

    with pytest.raises(ValueError, match="customVocab exceeds"):
        await ctl.update_settings(
            {
                "hotkey": "ctrl+shift+space",
                "customVocab": "x" * (web_api._SETTINGS_PROMPT_MAX_BYTES + 1),
            }
        )

    assert web_api.Config.HOTKEY == "ctrl+alt+space"
    assert web_api.Config.CUSTOM_VOCAB == "existing"
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_rejects_oversized_api_secret(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    ctl = ScriberWebController(asyncio.get_running_loop())

    with pytest.raises(ValueError, match=r"apiKeys\.openai exceeds"):
        await ctl.update_settings({"apiKeys": {"openai": "x" * (web_api._SETTINGS_SECRET_MAX_BYTES + 1)}})

    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_rejects_invalid_onnx_selection_before_mutation(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", "parakeet-primeline")
    monkeypatch.setattr(web_api.Config, "ONNX_QUANTIZATION", "int8")
    ctl = ScriberWebController(asyncio.get_running_loop())

    with pytest.raises(ValueError, match="Unknown ONNX model"):
        await ctl.update_settings({"onnxModel": "arbitrary/remote-model"})
    with pytest.raises(ValueError, match="is not supported"):
        await ctl.update_settings({"onnxQuantization": "fp16"})

    assert web_api.Config.ONNX_MODEL == "parakeet-primeline"
    assert web_api.Config.ONNX_QUANTIZATION == "int8"
    ctl.shutdown()


@pytest.mark.asyncio
async def test_cohere_settings_select_q4_atomically_and_reject_a_missing_model_before_live_capture(
    monkeypatch, tmp_path, failed_session_database
):
    from src import cohere_model as cohere, onnx_stt

    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_STT_FALLBACKS", "openai")
    monkeypatch.setenv("SCRIBER_ONNX_MODEL", "parakeet-primeline")
    monkeypatch.setenv("SCRIBER_ONNX_QUANTIZATION", "int8")
    monkeypatch.setattr(web_api.Config, "ONNX_MODEL", "parakeet-primeline")
    monkeypatch.setattr(web_api.Config, "ONNX_QUANTIZATION", "int8")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "onnx_local")
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    monkeypatch.setattr(onnx_stt, "get_model_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(onnx_stt, "is_onnx_available", lambda: True)
    release = MagicMock()
    monkeypatch.setattr(onnx_stt, "release_idle_model", release)
    ctl = ScriberWebController(asyncio.get_running_loop())
    try:
        with pytest.raises(ValueError, match="is not supported"):
            await ctl.update_settings({"onnxModel": cohere.MODEL_ID, "onnxQuantization": "int8"})
        assert web_api.Config.ONNX_MODEL == "parakeet-primeline"
        settings = await ctl.update_settings({"onnxModel": cohere.MODEL_ID})
        assert settings["onnxModel"] == cohere.MODEL_ID and settings["onnxQuantization"] == "q4"
        assert ctl._provider_candidates() == ["onnx_local"]
        issue = await ctl.start_listening()
        assert issue and issue.code == "onnx_model_missing" and issue.message == cohere.MISSING_ERROR
        assert not ctl._is_listening
        with pytest.raises(ValueError, match="is not supported"):
            await ctl.update_settings({"onnxModel": "parakeet-primeline", "onnxQuantization": "q4"})
        assert web_api.Config.ONNX_MODEL == cohere.MODEL_ID and web_api.Config.ONNX_QUANTIZATION == "q4"
        release.assert_not_called()
        restored = await ctl.update_settings({"onnxModel": "parakeet-primeline"})
        assert restored["onnxQuantization"] == "int8"
        release.assert_called_once_with(cohere.MODEL_ID)
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_update_waits_for_inflight_persistence_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "0")
    persist_started = threading.Event()
    release_persist = threading.Event()

    def _persist() -> None:
        persist_started.set()
        assert release_persist.wait(timeout=2)

    monkeypatch.setattr(web_api.Config, "persist_settings_files", _persist)
    ctl = ScriberWebController(asyncio.get_running_loop())

    await ctl.update_settings({"language": "en"})
    assert await asyncio.to_thread(persist_started.wait, 1)
    second_update = asyncio.create_task(ctl.update_settings({"language": "de"}))
    await asyncio.sleep(0.02)
    assert second_update.done() is False

    release_persist.set()
    await asyncio.wait_for(second_update, timeout=1)
    await asyncio.sleep(0)
    if ctl._settings_persist_task is not None:
        await asyncio.gather(ctl._settings_persist_task, return_exceptions=True)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_flushes_pending_persist_on_shutdown(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    persist_mock = MagicMock()
    monkeypatch.setattr(web_api.Config, "persist_settings_files", persist_mock)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    await ctl.update_settings({"language": "de"})

    assert persist_mock.call_count == 0

    ctl.shutdown()

    assert persist_mock.call_count == 1


@pytest.mark.asyncio
async def test_shutdown_continues_after_retained_meeting_recorder_stop_timeout(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    ctl = ScriberWebController(asyncio.get_running_loop())
    cleanup_calls = []

    class TimeoutRecorder:
        def stop(self, *, timeout):
            cleanup_calls.append(("timeout_recorder", timeout))
            raise RuntimeError("Meeting audio reader did not stop before the timeout.")

    class HealthyRecorder:
        def stop(self, *, timeout):
            cleanup_calls.append(("healthy_recorder", timeout))

    ctl._meeting_recorders = {
        "retained-timeout": TimeoutRecorder(),
        "other-recorder": HealthyRecorder(),
    }
    ctl._keyboard = MagicMock()
    ctl._mic_prewarm = MagicMock()
    ctl._device_monitor = MagicMock()
    flush_settings = MagicMock()
    monkeypatch.setattr(ctl, "_flush_settings_persist_sync", flush_settings)

    ctl.shutdown()

    assert cleanup_calls == [
        ("timeout_recorder", 1.0),
        ("healthy_recorder", 1.0),
    ]
    assert ctl._meeting_recorders == {}
    ctl._keyboard.clear_all_hotkeys.assert_called_once_with()
    ctl._mic_prewarm.stop.assert_called_once_with()
    ctl._device_monitor.stop.assert_called_once_with()
    flush_settings.assert_called_once_with()


@pytest.mark.asyncio
async def test_settings_round_trips_azure_mai_model(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.Config, "AZURE_MAI_MODEL", "MAI-Transcribe-2", raising=False)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    settings = await ctl.update_settings({"apiKeys": {"azureMaiModel": "mai-transcribe-1"}})

    assert web_api.Config.AZURE_MAI_MODEL == "mai-transcribe-1"
    assert settings["apiKeys"]["azureMaiModel"] == "mai-transcribe-1"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trips_openrouter_summary_model_and_key(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.Config, "OPENROUTER_API_KEY", "", raising=False)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    settings = await ctl.update_settings(
        {
            "summarizationModel": "minimax/minimax-m3:nitro",
            "apiKeys": {"openrouter": "openrouter-secret"},
        }
    )

    assert web_api.Config.SUMMARIZATION_MODEL == "minimax/minimax-m3:nitro"
    assert web_api.Config.OPENROUTER_API_KEY == "openrouter-secret"
    assert settings["summarizationModel"] == "minimax/minimax-m3:nitro"
    assert settings["apiKeys"]["openrouter"] == "openrouter-secret"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trips_custom_openrouter_summary_and_post_processing_models(monkeypatch, tmp_path):
    from src import config as config_module

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings(
        {
            "summarizationModel": "acme-labs/summary-v2",
            "postProcessingModel": "acme-labs/cleanup-v3",
        }
    )

    assert web_api.Config.SUMMARIZATION_MODEL == "acme-labs/summary-v2"
    assert web_api.Config.POST_PROCESSING_MODEL == "acme-labs/cleanup-v3"
    assert settings["summarizationModel"] == "acme-labs/summary-v2"
    assert settings["postProcessingModel"] == "acme-labs/cleanup-v3"
    assert config_module._json_settings["summarizationModel"] == "acme-labs/summary-v2"
    assert config_module._json_settings["postProcessingModel"] == "acme-labs/cleanup-v3"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trips_explicit_live_mic_fallback_model(monkeypatch, tmp_path):
    from src import config as config_module

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    monkeypatch.setattr(
        web_api.Config,
        "POST_PROCESSING_FALLBACK_MODEL",
        web_api.Config.DEFAULT_POST_PROCESSING_FALLBACK_MODEL,
        raising=False,
    )
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings({"postProcessingFallbackModel": "z-ai/glm-5.3-flash:nitro"})

    assert web_api.Config.POST_PROCESSING_FALLBACK_MODEL == "z-ai/glm-5.3-flash:nitro"
    assert settings["postProcessingFallbackModel"] == "z-ai/glm-5.3-flash:nitro"
    assert ctl.get_settings()["postProcessingFallbackModel"] == "z-ai/glm-5.3-flash:nitro"
    assert config_module._json_settings["postProcessingFallbackModel"] == "z-ai/glm-5.3-flash:nitro"

    with pytest.raises(ValueError, match="postProcessingFallbackModel"):
        await ctl.update_settings({"language": "de", "postProcessingFallbackModel": "cerebras/gemma-4-31b"})
    assert web_api.Config.POST_PROCESSING_FALLBACK_MODEL == "z-ai/glm-5.3-flash:nitro"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trips_meta_muse_models_and_key(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.Config, "MODEL_API_KEY", "", raising=False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings(
        {
            "summarizationModel": "muse-spark-1.3",
            "meetingAnalysisModel": "muse-spark-1.3",
            "apiKeys": {"meta": "meta-secret"},
        }
    )

    assert web_api.Config.SUMMARIZATION_MODEL == "muse-spark-1.3"
    assert web_api.Config.MEETING_ANALYSIS_MODEL == "muse-spark-1.3"
    assert web_api.Config.MODEL_API_KEY == "meta-secret"
    assert settings["summarizationModel"] == "muse-spark-1.3"
    assert settings["meetingAnalysisModel"] == "muse-spark-1.3"
    assert settings["apiKeys"]["meta"] == "meta-secret"

    for key in ("summarizationModel", "meetingAnalysisModel", "postProcessingModel"):
        with pytest.raises(ValueError):
            await ctl.update_settings({key: "muse-spark-1.3-contributor"})
    assert not web_api._meeting_llm_model_ready("muse-spark-1.3-contributor")
    for model in (
        "deepseek/deepseek-v4.1-flash-1017",
        "deepseek/deepseek-v4.1-flash-1214",
        "z-ai/glm-5.4",
        "minimax/minimax-m4",
        "google/gemini-3.8-flash",
        "gemini-3.8-flash",
        "cerebras/qwen-3.8-27b",
        "gpt-6-luna",
        "gpt-6.2-sol",
    ):
        updated = await ctl.update_settings({"meetingAnalysisModel": model})
        assert updated["meetingAnalysisModel"] == model
        assert updated["summarizationModel"] == "muse-spark-1.3"
        assert updated["meetingFinalProvider"] == settings["meetingFinalProvider"]

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_selects_openrouter_mai_stt_with_the_shared_key(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.Config, "OPENROUTER_API_KEY", "", raising=False)
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "soniox", raising=False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings(
        {
            "defaultSttService": "openrouter_stt",
            "apiKeys": {"openrouter": "one-openrouter-key"},
        }
    )

    assert web_api.Config.DEFAULT_STT_SERVICE == "openrouter_stt"
    assert web_api.Config.OPENROUTER_API_KEY == "one-openrouter-key"
    assert settings["defaultSttService"] == "openrouter_stt"
    assert settings["apiKeys"]["openrouter"] == "one-openrouter-key"
    assert settings["transcriptionProviderModels"]["openrouter_stt"] == "microsoft/mai-transcribe-2.5"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trips_celeris_models_and_key(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.Config, "CELERIS_API_KEY", "", raising=False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings(
        {
            "summarizationModel": "celeris-1",
            "meetingAnalysisModel": "celeris-1",
            "apiKeys": {"celeris": "celeris-secret"},
        }
    )

    assert web_api.Config.SUMMARIZATION_MODEL == "celeris-1"
    assert web_api.Config.MEETING_ANALYSIS_MODEL == "celeris-1"
    assert web_api.Config.CELERIS_API_KEY == "celeris-secret"
    assert settings["summarizationModel"] == "celeris-1"
    assert settings["meetingAnalysisModel"] == "celeris-1"
    assert settings["apiKeys"]["celeris"] == "celeris-secret"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trips_and_persists_modulate_key_and_meeting_provider(monkeypatch, tmp_path):
    from src import config as config_module

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    monkeypatch.setattr(web_api.Config, "MODULATE_API_KEY", "", raising=False)
    monkeypatch.setattr(web_api.Config, "MEETING_FINAL_PROVIDER", "soniox_async", raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    ctl = ScriberWebController(asyncio.get_running_loop())

    await ctl.update_settings(
        {
            "apiKeys": {"modulate": "modulate-secret"},
            "meetingFinalProvider": "modulate_async",
        }
    )
    settings = ctl.get_settings()

    assert web_api.Config.get_api_key("modulate") == "modulate-secret"
    assert settings["apiKeys"]["modulate"] == "modulate-secret"
    assert settings["meetingFinalProvider"] == "modulate_async"
    assert config_module._json_settings["meetingFinalProvider"] == "modulate_async"

    target = tmp_path / "modulate.env"
    web_api.Config.persist_to_env_file(str(target))
    contents = target.read_text(encoding="utf-8")
    assert contents.count("MODULATE_API_KEY=") == 1
    assert "MODULATE_API_KEY=modulate-secret" in contents

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trip_youtube_caption_preference(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(web_api.Config, "YOUTUBE_PREFER_CAPTIONS", True, raising=False)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    settings = await ctl.update_settings({"youtubePreferCaptions": False})

    assert web_api.Config.YOUTUBE_PREFER_CAPTIONS is False
    assert settings["youtubePreferCaptions"] is False

    ctl.shutdown()


@pytest.mark.asyncio
async def test_settings_round_trip_meeting_pipeline_preferences(monkeypatch, tmp_path):
    from src import config as config_module

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setattr(config_module, "_json_settings", dict(config_module._json_settings))
    for name, value in {
        "MEETING_TRANSCRIPTION_MODE": "live_final",
        "MEETING_FINAL_PROVIDER": "soniox_async",
        "MEETING_ANALYSIS_MODEL": "gemini-flash-latest",
        "MEETING_SMART_TURN_ENABLED": True,
        "MEETING_AUTO_ANALYZE": True,
        "MEETING_AEC_ENABLED": True,
        "MEETING_AUDIO_RETENTION_DAYS": 0,
    }.items():
        monkeypatch.setattr(web_api.Config, name, value, raising=False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings(
        {
            "meetingTranscriptionMode": "final_only",
            "meetingFinalProvider": "assemblyai",
            "meetingAnalysisModel": "gemini-3.5-flash",
            "meetingSmartTurnEnabled": False,
            "meetingAutoAnalyze": False,
            "meetingAecEnabled": False,
            "meetingAudioRetentionDays": 30,
        }
    )

    assert settings["meetingTranscriptionMode"] == "final_only"
    assert settings["meetingFinalProvider"] == "assemblyai"
    assert settings["meetingAnalysisModel"] == "gemini-3.5-flash"
    assert settings["meetingSmartTurnEnabled"] is False
    assert settings["meetingAutoAnalyze"] is False
    assert settings["meetingAecEnabled"] is False
    assert settings["meetingAudioRetentionDays"] == 30
    assert config_module._json_settings["meetingTranscriptionMode"] == "final_only"
    assert config_module._json_settings["meetingFinalProvider"] == "assemblyai"
    assert config_module._json_settings["meetingAudioRetentionDays"] == 30

    with pytest.raises(ValueError, match="Unsupported final meeting"):
        await ctl.update_settings(
            {
                "meetingFinalProvider": "unknown-provider",
                "meetingSmartTurnEnabled": True,
            }
        )
    assert web_api.Config.MEETING_FINAL_PROVIDER == "assemblyai"
    assert web_api.Config.MEETING_SMART_TURN_ENABLED is False

    with pytest.raises(ValueError, match="Unsupported meeting transcription mode"):
        await ctl.update_settings({"meetingTranscriptionMode": "minute_chunks"})
    assert web_api.Config.MEETING_TRANSCRIPTION_MODE == "final_only"
    ctl.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("always_on", [True, False])
async def test_webcam_idle_policy_follows_always_on_and_allows_switch_to_headset(monkeypatch, tmp_path, always_on):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120)
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "Mikrofon (Insta360 Link)")
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "")
    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = ctl._mic_prewarm
    commands = []

    def shell_call(command, *_args, **_kwargs):
        commands.append(command)
        return {"success": True, "payload": {"prewarmId": "session", "stopped": True}}

    monkeypatch.setattr(manager, "_shell_call", shell_call)
    monkeypatch.setattr(manager, "_device_selection_payload", lambda *_args, **_kwargs: {})
    manager.update_input_devices([{"deviceId": "Mikrofon (Insta360 Link)"}, {"deviceId": "USB Headset"}])
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", always_on)
    try:
        assert await ctl._sync_idle_mic_prewarm_after_settings() is always_on
        await ctl._pause_idle_mic_prewarm_for_capture()
        ctl._resume_idle_mic_prewarm_after_capture()
        await _wait_for_prewarm_task(ctl)
        assert ctl._mic_post_recording_prewarm_handle is None
        assert manager.is_active is always_on
        assert commands == (["audioPrewarmStart", "audioPrewarmStop", "audioPrewarmStart"] if always_on else [])
        commands.clear()
        monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "USB Headset")
        assert await ctl._sync_idle_mic_prewarm_after_settings(force_route_restart=True) is always_on
        assert commands == (["audioPrewarmStop", "audioPrewarmStart"] if always_on else [])
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_controller_starts_idle_mic_prewarm_when_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]

    assert manager.resume_calls == 1
    assert manager.active is True

    ctl.shutdown()

    assert manager.stop_calls >= 1
    assert manager.active is False


@pytest.mark.asyncio
async def test_startup_idle_mic_prewarm_sync_retries_after_initial_attempt(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]

    manager.active = False
    await ctl._sync_idle_mic_prewarm_after_settings()

    assert manager.resume_calls == 2
    assert manager.active is True

    ctl.shutdown()


@pytest.mark.asyncio
async def test_controller_defers_persisted_prewarm_until_startup_device_refresh(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SCRIBER_DISABLE_DEVICE_MONITOR", raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    monkeypatch.setattr(web_api.DeviceMonitor, "start", lambda self: None)
    monkeypatch.setattr(
        web_api.DeviceMonitor,
        "last_devices_changed_reason",
        lambda self: "startup",
    )
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager.instances[-1]

    await asyncio.sleep(0)
    assert manager.resume_calls == 0
    assert manager.active is False

    ctl._on_devices_changed([{"deviceId": "default", "label": "Default"}])
    for _ in range(100):
        task = ctl._device_change_task
        if ctl._device_monitor_startup_ready.is_set() and (task is None or task.done()):
            break
        await asyncio.sleep(0.01)

    assert ctl._device_monitor_startup_ready.is_set()
    assert manager.resume_calls == 1
    assert manager.active is True

    ctl.shutdown()


@pytest.mark.asyncio
async def test_startup_prewarm_falls_back_when_device_refresh_never_arrives(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SCRIBER_DISABLE_DEVICE_MONITOR", raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    monkeypatch.setattr(web_api.DeviceMonitor, "start", lambda self: None)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager.instances[-1]

    active = await ctl._sync_startup_idle_mic_prewarm(device_refresh_timeout_seconds=0.01)

    assert active is True
    assert manager.resume_calls == 1
    assert manager.active is True

    ctl.shutdown()


@pytest.mark.asyncio
async def test_controller_uses_rust_idle_prewarm_manager_for_rust_audio_engine(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_AUDIO_ENGINE", "rust-wasapi")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]

    assert manager.resume_calls == 1
    assert manager.active is True
    assert ctl._mic_prewarm.engine == "rust-wasapi"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_toggles_idle_mic_prewarm(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager.instances[-1]

    await ctl.update_settings({"micAlwaysOn": True})

    assert web_api.Config.MIC_ALWAYS_ON is True
    assert manager.resume_calls == 1
    assert manager.active is True

    await ctl.update_settings({"micAlwaysOn": False})

    assert web_api.Config.MIC_ALWAYS_ON is False
    assert manager.resume_calls == 1
    assert manager.stop_calls >= 1
    assert "settings_disabled" in manager.stop_reasons
    assert manager.active is False

    ctl.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"micDevice": "Dock Mic, Windows WASAPI"},
        {"favoriteMic": "Dock Mic, Windows WASAPI"},
    ],
)
async def test_update_settings_route_change_restarts_active_idle_prewarm(
    monkeypatch,
    tmp_path,
    payload,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "default", raising=False)
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "", raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]
    assert manager.active is True
    assert manager.resume_calls == 1

    await ctl.update_settings(payload)

    assert manager.stop_calls == 1
    assert manager.stop_reasons == ["settings_route_changed"]
    assert manager.resume_calls == 2
    assert manager.active is True

    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_disabling_vad_discards_unused_silero_warmup(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "SEGMENT_SPEECH_WITH_VAD", True, raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    discard_mock = MagicMock()
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", discard_mock)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings({"segmentSpeechWithVad": False})

    assert settings["segmentSpeechWithVad"] is False
    assert web_api.Config.SEGMENT_SPEECH_WITH_VAD is False
    discard_mock.assert_called_once_with()
    ctl.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["energy_wave", "blue_flame", "blue_wave", "bars"])
async def test_settings_round_trip_overlay_visualizer_style_without_partial_invalid_update(
    monkeypatch,
    tmp_path,
    style,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC", "60")
    monkeypatch.setenv("SCRIBER_OVERLAY_VISUALIZER_STYLE", "bars")
    monkeypatch.setattr(web_api.Config, "LANGUAGE", "en")
    monkeypatch.setattr(web_api.Config, "OVERLAY_VISUALIZER_STYLE", "bars", raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings({"overlayVisualizerStyle": style})

    assert settings["overlayVisualizerStyle"] == style
    assert style == web_api.Config.OVERLAY_VISUALIZER_STYLE
    assert os.environ["SCRIBER_OVERLAY_VISUALIZER_STYLE"] == style

    with pytest.raises(ValueError, match="Unsupported overlay visualizer style"):
        await ctl.update_settings({"language": "de", "overlayVisualizerStyle": "unknown"})
    assert web_api.Config.LANGUAGE == "en"
    assert style == web_api.Config.OVERLAY_VISUALIZER_STYLE

    with pytest.raises(ValueError, match="must be a string"):
        await ctl.update_settings({"overlayVisualizerStyle": 1})
    assert style == web_api.Config.OVERLAY_VISUALIZER_STYLE
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_vad_cleanup_failure_does_not_roll_back_setting(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "SEGMENT_SPEECH_WITH_VAD", True, raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    discard_mock = MagicMock(side_effect=RuntimeError("cleanup failed"))
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", discard_mock)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings({"segmentSpeechWithVad": False})

    assert settings["segmentSpeechWithVad"] is False
    assert web_api.Config.SEGMENT_SPEECH_WITH_VAD is False
    discard_mock.assert_called_once_with()
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_enabling_vad_does_not_discard_cache(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "SEGMENT_SPEECH_WITH_VAD", False, raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    discard_mock = MagicMock()
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", discard_mock)
    ctl = ScriberWebController(asyncio.get_running_loop())

    settings = await ctl.update_settings({"segmentSpeechWithVad": True})

    assert settings["segmentSpeechWithVad"] is True
    assert web_api.Config.SEGMENT_SPEECH_WITH_VAD is True
    discard_mock.assert_not_called()
    ctl.shutdown()


@pytest.mark.asyncio
async def test_selecting_native_realtime_provider_discards_unused_vad_cache(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "mistral", raising=False)
    monkeypatch.setattr(web_api.Config, "SONIOX_MODE", "realtime", raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    discard_mock = MagicMock()
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", discard_mock)
    monkeypatch.setattr(web_api, "_pipeline_vad_cache_discard_pending", False)
    ctl = ScriberWebController(asyncio.get_running_loop())

    await ctl.update_settings({"defaultSttService": "modulate"})

    discard_mock.assert_called_once_with()
    ctl.shutdown()


@pytest.mark.asyncio
async def test_selecting_segmented_provider_keeps_vad_cache_available(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "modulate", raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    discard_mock = MagicMock()
    monkeypatch.setattr(web_api, "_discard_vad_cache_impl", discard_mock)
    ctl = ScriberWebController(asyncio.get_running_loop())

    await ctl.update_settings({"defaultSttService": "mistral"})

    discard_mock.assert_not_called()
    ctl.shutdown()


@pytest.mark.asyncio
async def test_update_settings_ignores_invalid_mic_always_on_type(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "persist_settings_files", MagicMock())
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager.instances[-1]

    settings = await ctl.update_settings({"micAlwaysOn": "false"})

    assert settings["micAlwaysOn"] is False
    assert web_api.Config.MIC_ALWAYS_ON is False
    assert manager.resume_calls == 0
    assert manager.stop_calls == 0

    ctl.shutdown()


@pytest.mark.asyncio
async def test_post_recording_prewarm_starts_temporarily_when_always_on_disabled(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120.0, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager.instances[-1]

    assert manager.resume_calls == 0
    assert manager.active is False

    ctl._resume_idle_mic_prewarm_after_capture()
    await _wait_for_prewarm_task(ctl)

    assert manager.resume_calls == 1
    assert manager.active is True
    assert manager.temporary is True
    assert ctl._mic_post_recording_prewarm_handle is not None

    ctl.shutdown()


@pytest.mark.asyncio
async def test_post_recording_prewarm_does_not_limit_always_on(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120.0, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]

    ctl._resume_idle_mic_prewarm_after_capture()

    assert manager.active is True
    assert manager.temporary is False
    assert ctl._mic_post_recording_prewarm_handle is None

    ctl.shutdown()


@pytest.mark.asyncio
async def test_post_recording_prewarm_expires_when_always_on_disabled(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120.0, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager.instances[-1]

    ctl._resume_idle_mic_prewarm_after_capture()
    await _wait_for_prewarm_task(ctl)
    ctl._cancel_post_recording_mic_prewarm_timer()
    ctl._expire_post_recording_mic_prewarm()

    for _ in range(50):
        if ctl._mic_post_recording_prewarm_stop_task is None:
            break
        await asyncio.sleep(0.01)

    assert manager.active is False
    assert "post_recording_idle_expired" in manager.stop_reasons

    ctl.shutdown()


@pytest.mark.asyncio
async def test_mic_watchdog_checks_idle_prewarm(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]
    manager.active = False

    await ctl._run_mic_watchdog_check()

    assert manager.ensure_calls == 1
    assert manager.active is True
    assert ctl.get_audio_diagnostics()["microphone"]["prewarm"]["ensureCalls"] == 1

    ctl.shutdown()


@pytest.mark.asyncio
async def test_mic_watchdog_persists_idle_prewarm_recovery_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _RecoveringFakeMicPrewarmManager)
    _RecoveringFakeMicPrewarmManager.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    await _wait_for_prewarm_task(ctl)
    manager = _RecoveringFakeMicPrewarmManager.instances[-1]
    manager.active = False

    await ctl._run_mic_watchdog_check()

    assert manager.ensure_calls == 1
    assert manager.active is True
    watchdog = ctl.get_audio_diagnostics()["watchdog"]
    last_warning = watchdog["lastWarning"]
    assert last_warning["message"] == "Idle microphone watchdog recovered prewarm stream"
    assert last_warning["diagnostics"]["healthRestartCount"] == 1
    assert last_warning["diagnostics"]["lastHealthError"] == "missingPrewarmSession"
    assert last_warning["diagnostics"]["recentEvents"][0]["event"] == "health_restart"

    ctl.shutdown()


@pytest.mark.asyncio
async def test_mic_watchdog_checks_active_pipeline(monkeypatch, tmp_path):
    class _FakePipeline:
        def __init__(self):
            self.health_calls = []

        def ensure_audio_health(self, **kwargs):
            self.health_calls.append(kwargs)
            return True

        def audio_diagnostics(self):
            return {"running": True, "streamActive": True}

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)

    ctl = ScriberWebController(asyncio.get_running_loop())
    pipeline = _FakePipeline()
    ctl._pipeline = pipeline
    ctl._is_listening = True

    await ctl._run_mic_watchdog_check()

    assert pipeline.health_calls == [{"reason": "watchdog", "max_callback_gap_seconds": 15.0}]
    assert ctl.get_audio_diagnostics()["microphone"]["activeCapture"]["streamActive"] is True

    ctl.shutdown()


@pytest.mark.asyncio
async def test_mic_watchdog_persists_last_active_warning_snapshot(monkeypatch, tmp_path):
    class _FakePipeline:
        def __init__(self):
            self.health_calls = []

        def ensure_audio_health(self, **kwargs):
            self.health_calls.append(kwargs)
            return False

        def audio_diagnostics(self):
            return {
                "running": True,
                "engine": "rust-wasapi",
                "frameSource": "rust-frame-pipe",
                "streamActive": True,
                "lastHealthFailureReason": "staleCallbacks",
                "healthRestartThrottleCount": 1,
                "lastHealthRestartThrottledReason": "watchdog:staleCallbacks",
            }

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)

    ctl = ScriberWebController(asyncio.get_running_loop())
    pipeline = _FakePipeline()
    ctl._pipeline = pipeline
    ctl._is_listening = True

    await ctl._run_mic_watchdog_check()

    watchdog = ctl.get_audio_diagnostics()["watchdog"]
    last_warning = watchdog["lastWarning"]
    assert last_warning["message"] == "Live microphone watchdog could not verify active capture"
    assert last_warning["recordedAt"]
    assert last_warning["recordedAtUptimeSeconds"] >= 0
    assert last_warning["diagnostics"]["lastHealthFailureReason"] == "staleCallbacks"
    assert last_warning["diagnostics"]["healthRestartThrottleCount"] == 1
    assert last_warning["diagnostics"]["lastHealthRestartThrottledReason"] == "watchdog:staleCallbacks"

    last_warning["diagnostics"]["lastHealthFailureReason"] = "mutated"
    assert (
        ctl.get_audio_diagnostics()["watchdog"]["lastWarning"]["diagnostics"]["lastHealthFailureReason"]
        == "staleCallbacks"
    )

    ctl.shutdown()


@pytest.mark.asyncio
async def test_recording_state_transition_broadcasts_state_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")

    ctl = ScriberWebController(asyncio.get_running_loop())
    payloads = []

    async def fake_broadcast(payload):
        payloads.append(payload)

    ctl.broadcast = fake_broadcast
    ctl._set_recording_state(web_api.RecordingState.INITIALIZING, context="test")
    for _ in range(10):
        if payloads:
            break
        await asyncio.sleep(0.01)

    assert payloads
    assert payloads[-1]["type"] == "state"
    assert payloads[-1]["recordingState"] == "initializing"
    assert payloads[-1]["listening"] is False

    ctl.shutdown()


@pytest.mark.asyncio
async def test_on_pipeline_done_ignores_stale_task():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    stale_task = asyncio.create_task(asyncio.sleep(0))
    current_task = asyncio.create_task(asyncio.sleep(1))

    ctl._pipeline_task = current_task
    ctl._is_listening = True
    ctl._is_stopping = True
    ctl._session_id = "active-session"

    await stale_task
    ctl._on_pipeline_done(stale_task, session_id="old-session")
    await asyncio.sleep(0.01)

    assert ctl._pipeline_task is current_task
    assert ctl._is_listening is True
    assert ctl._is_stopping is True
    assert ctl._session_id == "active-session"

    current_task.cancel()
    await asyncio.gather(current_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_get_state_reports_background_processing_flag():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    pending = loop.create_future()
    ctl._running_tasks["bg-task"] = pending

    state = ctl.get_state()
    assert state["backgroundProcessing"] is True
    assert state["recordingState"] == "idle"
    assert state["voiceEnrollmentActive"] is False

    ctl._voice_enrollment_active = True
    state = ctl.get_state()
    assert state["voiceEnrollmentActive"] is True

    pending.set_result(None)
    state = ctl.get_state()
    assert state["backgroundProcessing"] is False
    assert state["recordingState"] == "idle"


@pytest.mark.asyncio
async def test_runtime_and_health_contract_include_sidecar_fields():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    runtime = ctl.get_runtime_info()
    health = ctl.get_health()

    assert runtime["apiVersion"]
    assert runtime["version"] == web_api.app_version()
    assert runtime["workerVersion"]
    assert runtime["runtimeMode"] == "python-web"
    assert runtime["launchKind"] == "python-module"
    assert runtime["pid"] == health["pid"]
    assert runtime["host"] == "127.0.0.1"
    assert runtime["port"] == 8765
    assert runtime["startedAt"].endswith("Z")
    assert runtime["uptimeSeconds"] >= 0
    assert runtime["dataDir"]
    assert runtime["downloadsDir"]
    assert runtime["logsDir"]
    assert runtime["capabilities"]["rest"] is True
    assert runtime["capabilities"]["websocket"] is True
    assert runtime["capabilities"]["exports"] == ["pdf", "docx"]
    assert runtime["featureFlags"]["audioEngine"] == "rust-wasapi"
    assert runtime["featureFlags"]["requestedAudioEngine"] == "rust-wasapi"
    assert runtime["featureFlags"]["rustAudioRequested"] is True
    assert runtime["featureFlags"]["rustAudioAvailable"] is False
    assert runtime["featureFlags"]["nativeDeviceEvents"] == "auto"
    assert runtime["featureFlags"]["requestedNativeDeviceEvents"] == "auto"
    assert runtime["featureFlags"]["nativeDeviceEventsRequested"] is True
    assert runtime["featureFlags"]["sessionTokenRequired"] is False
    assert runtime["startup"]["deviceMonitor"] == "disabled"

    audio = ctl.get_audio_diagnostics()
    assert audio["apiVersion"] == runtime["apiVersion"]
    assert audio["runtimeMode"] == runtime["runtimeMode"]
    assert audio["pid"] == runtime["pid"]
    assert audio["featureFlags"]["audioEngine"] == runtime["featureFlags"]["audioEngine"]
    assert audio["provider"]["configured"]
    assert audio["provider"]["active"] is None
    assert audio["microphone"]["configuredDevice"]
    assert audio["microphone"]["prebufferMs"] >= 0
    assert audio["microphone"]["rustAudioFallbackCircuit"]["available"] is True
    assert audio["microphone"]["rustAudioFallbackCircuit"]["open"] is False
    assert audio["textInjection"]["method"]
    assert audio["textInjection"]["shellIpc"]["available"] is False
    assert audio["textInjection"]["shellIpc"]["pipeConfigured"] is False
    assert "onnxruntime" in audio["runtimeImports"]
    assert "pipecat.audio.vad.silero" in audio["runtimeImports"]

    assert health["ok"] is True
    assert health["ready"] is True
    assert health["version"] == runtime["version"]
    assert health["apiVersion"] == runtime["apiVersion"]
    assert health["host"] == runtime["host"]
    assert health["port"] == runtime["port"]
    assert health["startedAt"] == runtime["startedAt"]


@pytest.mark.asyncio
async def test_audio_diagnostics_include_global_rust_fallback_circuit(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")
    monkeypatch.setattr(
        web_api,
        "_rust_audio_fallback_circuit_diagnostics",
        lambda: {
            "available": True,
            "open": True,
            "reason": "pipeClosed",
            "remainingSeconds": 12.5,
            "cooldownSeconds": 60.0,
        },
    )

    ctl = ScriberWebController(asyncio.get_running_loop())
    audio = ctl.get_audio_diagnostics()

    circuit = audio["microphone"]["rustAudioFallbackCircuit"]
    assert circuit["available"] is True
    assert circuit["open"] is True
    assert circuit["reason"] == "pipeClosed"
    assert circuit["remainingSeconds"] == 12.5
    assert circuit["cooldownSeconds"] == 60.0

    ctl.shutdown()


@pytest.mark.asyncio
async def test_health_and_runtime_do_not_run_audio_import_diagnostics(monkeypatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    def fail_import_diagnostics():
        raise AssertionError("audio diagnostic imports must stay out of readiness paths")

    monkeypatch.setattr(web_api, "_audio_diagnostic_import_status", fail_import_diagnostics)

    runtime = ctl.get_runtime_info()
    health = ctl.get_health()

    assert runtime["apiVersion"]
    assert health["ok"] is True


@pytest.mark.asyncio
async def test_runtime_reports_rust_audio_as_requested_until_prototype_exists(monkeypatch):
    monkeypatch.setenv("SCRIBER_AUDIO_ENGINE", "rust-wasapi")
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    runtime = ctl.get_runtime_info()

    assert runtime["featureFlags"]["requestedAudioEngine"] == "rust-wasapi"
    assert runtime["featureFlags"]["rustAudioRequested"] is True
    assert runtime["featureFlags"]["rustAudioAvailable"] is False
    assert runtime["featureFlags"]["audioEngine"] == "rust-wasapi"


@pytest.mark.asyncio
async def test_audio_diagnostics_include_private_native_endpoint_mapping(monkeypatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: False)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        _install_fake_sounddevice_module(
            monkeypatch,
            devices=[
                {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
                {"name": "Dock Mic, MME", "max_input_channels": 1, "hostapi": 0},
            ],
            hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
            default_input=0,
        )
        monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "Mikrofon (2- Dock Mic)", raising=False)
        monkeypatch.setattr(
            web_api,
            "collect_native_capture_endpoint_inventory",
            lambda: [
                {
                    "endpointIdHash": "hashed-native-endpoint",
                    "friendlyName": "Dock Mic",
                    "flow": "capture",
                    "isDefault": True,
                }
            ],
        )

        audio = ctl.get_audio_diagnostics()
        mapping = audio["microphone"]["nativeEndpointMapping"]
        microphones = ctl.list_microphones()

        assert mapping["available"] is True
        assert mapping["nativeInventoryAvailable"] is True
        assert mapping["source"] == "pycaw"
        assert mapping["favoriteMicNormalized"] == "dock mic"
        assert mapping["mappings"][0]["nativeEndpointIdHash"] == "hashed-native-endpoint"
        assert "endpointId" not in mapping["mappings"][0]
        assert microphones[1]["deviceId"] == "Dock Mic, Windows WASAPI"
    finally:
        ctl.shutdown()


@pytest.mark.asyncio
async def test_audio_diagnostics_reports_rust_probe_unavailable_without_shell_ipc(monkeypatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.delenv("SCRIBER_AUDIO_ENGINE", raising=False)
    monkeypatch.delenv("SCRIBER_RUST_AUDIO_PROBE", raising=False)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: False)
    monkeypatch.setattr(web_api, "call_shell_ipc", MagicMock())
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        audio = ctl.get_audio_diagnostics()
    finally:
        ctl.shutdown()

    assert audio["microphone"]["rustAudioProbe"]["requested"] is True
    assert audio["microphone"]["rustAudioProbe"]["available"] is False
    assert audio["microphone"]["rustAudioProbe"]["reason"] == "shellIpcUnavailable"
    web_api.call_shell_ipc.assert_not_called()


@pytest.mark.asyncio
async def test_audio_diagnostics_prefers_rust_native_endpoint_inventory_for_mapping(monkeypatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    _install_fake_sounddevice_module(
        monkeypatch,
        devices=[
            {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
        ],
        hostapis=[{"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)
    monkeypatch.setattr(
        web_api,
        "collect_native_capture_endpoint_inventory",
        lambda: [
            {
                "endpointIdHash": "pycaw-hash",
                "friendlyName": "Dock Mic",
                "flow": "capture",
                "isDefault": True,
            }
        ],
    )

    def fake_shell_ipc(command, payload=None, **kwargs):
        if command == "nativeDeviceEventsStatus":
            return {
                "success": True,
                "payload": {
                    "source": "tauri",
                    "monitorKind": "wasapi-imm-notification",
                    "available": True,
                    "running": True,
                    "registered": True,
                    "effectiveMode": "observe-only",
                },
                "errorCode": None,
                "fallbackReason": None,
            }
        if command == "audioProbe":
            return {
                "success": True,
                "payload": {
                    "engine": "rust-wasapi",
                    "available": True,
                    "source": "rust-wasapi",
                    "selectedNativeEndpointIdHash": "rust-hash",
                },
                "errorCode": None,
                "fallbackReason": None,
            }
        assert command == "audioEndpointInventory"
        return {
            "success": True,
            "payload": {
                "engine": "rust-wasapi",
                "inventoryKind": "wasapi-capture-endpoints",
                "available": True,
                "source": "rust-wasapi",
                "endpoints": [
                    {
                        "endpointIdHash": "rust-hash",
                        "friendlyName": "Dock Mic",
                        "flow": "capture",
                        "isDefault": True,
                    }
                ],
            },
            "errorCode": None,
            "fallbackReason": None,
        }

    call_mock = MagicMock(side_effect=fake_shell_ipc)
    monkeypatch.setattr(web_api, "call_shell_ipc", call_mock)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        audio = ctl.get_audio_diagnostics()
    finally:
        ctl.shutdown()

    inventory = audio["microphone"]["rustNativeEndpointInventory"]
    native_events = audio["microphone"]["nativeDeviceEvents"]
    mapping = audio["microphone"]["nativeEndpointMapping"]
    calls = [(call.args[0], call.args[1]) for call in call_mock.call_args_list]
    assert ("audioEndpointInventory", {}) in calls
    assert ("nativeDeviceEventsStatus", {}) in calls
    assert inventory["available"] is True
    assert inventory["source"] == "rust-wasapi"
    assert native_events["registered"] is True
    assert native_events["effectiveMode"] == "observe-only"
    assert mapping["source"] == "rust-wasapi"
    assert mapping["rustInventoryAvailable"] is True
    assert mapping["mappings"][0]["nativeEndpointIdHash"] == "rust-hash"
    assert "pycaw-hash" not in str(mapping)
    assert "SWD\\MMDEVAPI" not in str(inventory)
    assert "endpointId" not in mapping["mappings"][0]


@pytest.mark.asyncio
async def test_audio_diagnostics_runs_rust_probe_when_requested(monkeypatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_AUDIO_ENGINE", "rust-wasapi")
    monkeypatch.setattr(web_api.Config, "MIC_BLOCK_SIZE", 640, raising=False)
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)

    def fake_shell_ipc(command, payload=None, **kwargs):
        if command == "audioEndpointInventory":
            return {"success": True, "payload": {"available": False}, "errorCode": None, "fallbackReason": None}
        if command == "nativeDeviceEventsStatus":
            return {
                "success": True,
                "payload": {"available": True, "running": True, "registered": True},
                "errorCode": None,
                "fallbackReason": None,
            }
        assert command == "audioProbe"
        return {
            "success": True,
            "payload": {
                "engine": "rust-wasapi",
                "probeKind": "wasapi-passive",
                "available": True,
                "endpointIdHash": "redacted-endpoint",
                "mixFormat": {"sampleRate": 48000, "channels": 2},
                "callbackCount": 0,
                "droppedFrameCount": 0,
                "closeStatus": "closed",
            },
            "errorCode": None,
            "fallbackReason": None,
        }

    call_mock = MagicMock(side_effect=fake_shell_ipc)
    monkeypatch.setattr(web_api, "call_shell_ipc", call_mock)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        audio = ctl.get_audio_diagnostics()
    finally:
        ctl.shutdown()

    probe = audio["microphone"]["rustAudioProbe"]
    assert probe["requested"] is True
    assert probe["available"] is True
    assert probe["ipcSuccess"] is True
    assert probe["endpointIdHash"] == "redacted-endpoint"
    assert probe["callbackCount"] == 0
    probe_calls = [call for call in call_mock.call_args_list if call.args[0] == "audioProbe"]
    assert len(probe_calls) == 1
    command, payload = probe_calls[0].args[:2]
    assert payload["sampleRate"] == 16000
    assert payload["channels"] == 1
    assert payload["blockSize"] == 640
    assert "endpointId" not in probe


@pytest.mark.asyncio
async def test_audio_diagnostics_rust_probe_sends_selected_native_endpoint_hash(monkeypatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_AUDIO_ENGINE", "rust-wasapi")
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "Dock Mic, Windows WASAPI", raising=False)
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "Dock Mic, Windows WASAPI", raising=False)
    _install_fake_sounddevice_module(
        monkeypatch,
        devices=[
            {"name": "Built-in Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
            {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
        ],
        hostapis=[{"name": "MME"}, {"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(
        web_api,
        "collect_native_capture_endpoint_inventory",
        lambda: [
            {
                "endpointIdHash": "built-in-hash",
                "friendlyName": "Built-in Mic",
                "flow": "capture",
                "isDefault": True,
            },
            {
                "endpointIdHash": "dock-hash",
                "friendlyName": "Dock Mic",
                "flow": "capture",
                "isDefault": False,
            },
        ],
    )
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)

    def fake_shell_ipc(command, payload=None, **kwargs):
        if command == "audioEndpointInventory":
            return {"success": True, "payload": {"available": False}, "errorCode": None, "fallbackReason": None}
        if command == "nativeDeviceEventsStatus":
            return {
                "success": True,
                "payload": {"available": True, "running": True, "registered": True},
                "errorCode": None,
                "fallbackReason": None,
            }
        assert command == "audioProbe"
        return {
            "success": True,
            "payload": {
                "engine": "rust-wasapi",
                "probeKind": "wasapi-passive",
                "available": True,
                "endpointIdHash": "dock-hash",
                "selection": "nativeEndpointHash",
                "endpointSelection": {
                    "mode": "nativeEndpointHash",
                    "selectedNativeEndpointIdHash": "dock-hash",
                },
                "callbackCount": 0,
                "droppedFrameCount": 0,
                "closeStatus": "closed",
            },
            "errorCode": None,
            "fallbackReason": None,
        }

    call_mock = MagicMock(side_effect=fake_shell_ipc)
    monkeypatch.setattr(web_api, "call_shell_ipc", call_mock)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        audio = ctl.get_audio_diagnostics()
    finally:
        ctl.shutdown()

    probe = audio["microphone"]["rustAudioProbe"]
    probe_calls = [call for call in call_mock.call_args_list if call.args[0] == "audioProbe"]
    assert len(probe_calls) == 1
    command, payload = probe_calls[0].args[:2]
    assert payload["devicePreference"] == "Dock Mic, Windows WASAPI"
    assert payload["portAudioLabel"] == "Dock Mic, Windows WASAPI"
    assert payload["nativeEndpointIdHash"] == "dock-hash"
    assert payload["nativeEndpointMatchReason"] in {"name", "normalizedName"}
    assert probe["endpointSelection"]["mode"] == "nativeEndpointHash"
    assert "SWD\\MMDEVAPI" not in str(payload)
    assert "SWD\\MMDEVAPI" not in str(probe)


@pytest.mark.asyncio
async def test_audio_diagnostics_rust_probe_prefers_rust_inventory_over_pycaw(monkeypatch):
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_AUDIO_ENGINE", "rust-wasapi")
    monkeypatch.setattr(web_api.Config, "MIC_DEVICE", "Dock Mic, Windows WASAPI", raising=False)
    monkeypatch.setattr(web_api.Config, "FAVORITE_MIC", "Dock Mic, Windows WASAPI", raising=False)
    _install_fake_sounddevice_module(
        monkeypatch,
        devices=[
            {"name": "Dock Mic, Windows WASAPI", "max_input_channels": 1, "hostapi": 1},
        ],
        hostapis=[{"name": "Windows WASAPI"}],
        default_input=0,
    )
    monkeypatch.setattr(
        web_api,
        "collect_native_capture_endpoint_inventory",
        lambda: [
            {
                "endpointIdHash": "pycaw-hash",
                "friendlyName": "Dock Mic",
                "flow": "capture",
                "isDefault": True,
            }
        ],
    )
    monkeypatch.setattr(web_api, "shell_ipc_available", lambda: True)

    def fake_shell_ipc(command, payload=None, **kwargs):
        if command == "audioEndpointInventory":
            return {
                "success": True,
                "payload": {
                    "available": True,
                    "source": "rust-wasapi",
                    "endpoints": [
                        {
                            "endpointIdHash": "rust-hash",
                            "friendlyName": "Dock Mic",
                            "flow": "capture",
                            "isDefault": True,
                        }
                    ],
                },
                "errorCode": None,
                "fallbackReason": None,
            }
        if command == "nativeDeviceEventsStatus":
            return {
                "success": True,
                "payload": {"available": True, "running": True, "registered": True},
                "errorCode": None,
                "fallbackReason": None,
            }
        assert command == "audioProbe"
        assert payload["nativeEndpointIdHash"] == "rust-hash"
        assert payload["nativeEndpointInventorySource"] == "rust-wasapi"
        return {
            "success": True,
            "payload": {
                "available": True,
                "endpointIdHash": payload["nativeEndpointIdHash"],
                "endpointSelection": {"mode": "nativeEndpointHash"},
            },
            "errorCode": None,
            "fallbackReason": None,
        }

    call_mock = MagicMock(side_effect=fake_shell_ipc)
    monkeypatch.setattr(web_api, "call_shell_ipc", call_mock)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    try:
        audio = ctl.get_audio_diagnostics()
    finally:
        ctl.shutdown()

    probe = audio["microphone"]["rustAudioProbe"]
    probe_calls = [call for call in call_mock.call_args_list if call.args[0] == "audioProbe"]
    assert len(probe_calls) == 1
    payload = probe_calls[0].args[1]
    assert payload["nativeEndpointIdHash"] == "rust-hash"
    assert payload["nativeEndpointInventorySource"] == "rust-wasapi"
    assert "pycaw-hash" not in str(payload)
    assert probe["endpointIdHash"] == "rust-hash"


@pytest.mark.asyncio
async def test_runtime_reports_native_device_event_flag(monkeypatch):
    monkeypatch.setenv("SCRIBER_NATIVE_DEVICE_EVENTS", "0")
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    runtime = ctl.get_runtime_info()
    audio = ctl.get_audio_diagnostics()

    assert runtime["featureFlags"]["nativeDeviceEvents"] == "disabled"
    assert runtime["featureFlags"]["requestedNativeDeviceEvents"] == "0"
    assert runtime["featureFlags"]["nativeDeviceEventsRequested"] is False
    assert audio["featureFlags"]["nativeDeviceEvents"] == "disabled"


@pytest.mark.asyncio
async def test_register_hotkeys_can_be_disabled_for_runtime_smoke(monkeypatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    monkeypatch.setenv("SCRIBER_DISABLE_HOTKEYS", "1")
    ctl.register_hotkeys()

    assert ctl._keyboard is None


@pytest.mark.asyncio
async def test_low_input_warning_emits_and_clears():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    ctl._session_id = "s1"
    ctl._is_listening = True
    ctl._mic_low_rms_warn_after_secs = 0.01
    ctl._mic_low_rms_threshold = 0.001
    ctl._mic_low_rms_clear_threshold = 0.002

    with patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock:
        ctl._on_audio_level(0.0, session_id="s1")
        await asyncio.sleep(0.03)
        ctl._on_audio_level(0.0, session_id="s1")
        await asyncio.sleep(0.05)

        assert ctl.get_state()["inputWarning"]
        assert ctl.get_state()["inputWarningCode"] == "mic_level_very_low"
        assert ctl.get_state()["inputWarningActions"]
        active_payloads = [
            call.args[0]
            for call in broadcast_mock.await_args_list
            if call.args and isinstance(call.args[0], dict) and call.args[0].get("type") == "input_warning"
        ]
        assert any(payload.get("active") is True for payload in active_payloads)
        assert any(payload.get("code") == "mic_level_very_low" for payload in active_payloads)
        assert any(payload.get("actions") for payload in active_payloads)

        ctl._on_audio_level(0.02, session_id="s1")
        await asyncio.sleep(0.05)
        assert ctl.get_state()["inputWarning"] == ""
        assert ctl.get_state()["inputWarningCode"] == ""
        assert ctl.get_state()["inputWarningActions"] == []
        inactive_payloads = [
            call.args[0]
            for call in broadcast_mock.await_args_list
            if call.args and isinstance(call.args[0], dict) and call.args[0].get("type") == "input_warning"
        ]
        assert any(payload.get("active") is False for payload in inactive_payloads)


@pytest.mark.asyncio
async def test_input_warning_ignores_stale_session_and_malformed_actions():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    ctl._session_id = "current-session"

    with patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock:
        ctl._set_input_warning(
            "Should not apply",
            code="mic_level_very_low",
            actions=[{"id": "settings", "label": "Settings", "uri": "/settings"}],
            session_id="stale-session",
        )
        await asyncio.sleep(0)

        assert ctl.get_state()["inputWarning"] == ""
        assert ctl.get_state()["inputWarningActions"] == []
        broadcast_mock.assert_not_awaited()

        ctl._set_input_warning(
            "Microphone input is very low.",
            code="mic_level_very_low",
            actions=[
                {"id": "settings", "label": "Open settings", "uri": "/settings"},
                {"id": "", "label": "Missing id", "uri": "/settings"},
                {"id": "missing-uri", "label": "Missing URI", "uri": ""},
                "not-an-action",
            ],
            session_id="current-session",
        )
        await asyncio.sleep(0.05)

    state = ctl.get_state()
    assert state["inputWarning"] == "Microphone input is very low."
    assert state["inputWarningCode"] == "mic_level_very_low"
    assert state["inputWarningActions"] == [{"id": "settings", "label": "Open settings", "uri": "/settings"}]
    payloads = [
        call.args[0]
        for call in broadcast_mock.await_args_list
        if call.args and isinstance(call.args[0], dict) and call.args[0].get("type") == "input_warning"
    ]
    assert payloads[-1]["sessionId"] == "current-session"
    assert payloads[-1]["actions"] == [{"id": "settings", "label": "Open settings", "uri": "/settings"}]


@pytest.mark.asyncio
async def test_broadcast_skips_serialization_without_clients():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    with patch.object(json, "dumps", side_effect=AssertionError("should not serialize")):
        await ctl.broadcast({"type": "status", "status": "Idle"})


@pytest.mark.asyncio
async def test_audio_level_skips_broadcast_work_without_clients_or_overlay():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    ctl._session_id = "s1"
    ctl._is_listening = True

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch.object(ctl, "_enqueue_audio_broadcast") as enqueue_mock,
        patch("src.web_api.update_overlay_audio") as overlay_mock,
    ):
        ctl._on_audio_level(0.02, session_id="s1")
        await asyncio.sleep(0)

    enqueue_mock.assert_not_called()
    broadcast_mock.assert_not_awaited()
    overlay_mock.assert_not_called()


@pytest.mark.asyncio
async def test_audio_level_broadcast_is_throttled_to_sixty_hz():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    ctl._session_id = "s1"
    ctl._client_count = 1
    isolated_loop = MagicMock()

    with (
        patch.object(ctl, "_update_input_warning"),
        patch.object(ctl, "_loop", isolated_loop),
        patch("src.web_api.time.monotonic", side_effect=[100.0, 100.01, 100.02]),
    ):
        ctl._on_audio_level(0.02, session_id="s1")
        ctl._on_audio_level(0.03, session_id="s1")
        ctl._on_audio_level(0.04, session_id="s1")

    assert isolated_loop.call_soon_threadsafe.call_count == 2


@pytest.mark.asyncio
async def test_audio_level_broadcast_coalesces_pending_payloads():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    delivered: list[float] = []

    async def slow_broadcast(payload):
        delivered.append(float(payload["rms"]))
        if len(delivered) == 1:
            first_started.set()
            await release_first.wait()

    with patch.object(ctl, "broadcast", side_effect=slow_broadcast):
        ctl._enqueue_audio_broadcast({"type": "audio_level", "rms": 0.1})
        await first_started.wait()
        ctl._enqueue_audio_broadcast({"type": "audio_level", "rms": 0.2})
        ctl._enqueue_audio_broadcast({"type": "audio_level", "rms": 0.3})
        release_first.set()
        task = ctl._audio_broadcast_task
        assert task is not None
        await task
        await asyncio.sleep(0)

    assert delivered == [0.1, 0.3]


@pytest.mark.asyncio
async def test_transcript_broadcast_coalesces_interim_but_preserves_finals():
    ctl = ScriberWebController(asyncio.get_running_loop())
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    delivered: list[tuple[str, bool]] = []

    async def slow_broadcast(payload):
        delivered.append((str(payload["text"]), bool(payload["isFinal"])))
        if len(delivered) == 1:
            first_started.set()
            await release_first.wait()

    with patch.object(ctl, "broadcast", side_effect=slow_broadcast):
        ctl._queue_transcript_broadcast({"text": "partial-1", "isFinal": False}, False)
        await first_started.wait()
        ctl._queue_transcript_broadcast({"text": "partial-2", "isFinal": False}, False)
        ctl._queue_transcript_broadcast({"text": "partial-3", "isFinal": False}, False)
        ctl._queue_transcript_broadcast({"text": "final-1", "isFinal": True}, True)
        ctl._queue_transcript_broadcast({"text": "final-2", "isFinal": True}, True)
        ctl._queue_transcript_broadcast({"text": "next-partial", "isFinal": False}, False)
        release_first.set()
        task = ctl._transcript_broadcast_task
        assert task is not None
        await task

    assert delivered == [
        ("partial-1", False),
        ("final-1", True),
        ("final-2", True),
        ("next-partial", False),
    ]


@pytest.mark.asyncio
async def test_live_mic_persists_only_final_transcript_frames():
    ctl = ScriberWebController(asyncio.get_running_loop())
    session_id = "final-only-session"
    record = _make_record(session_id)
    ctl._session_id = session_id
    ctl._current = record

    ctl._on_transcription("unstable preview", False, session_id=session_id)
    assert record.content_text() == ""

    ctl._on_transcription("committed final", True, session_id=session_id)
    assert record.content_text() == "committed final"

    await asyncio.sleep(0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_transcript_broadcast_recovers_pending_events_after_task_failure():
    ctl = ScriberWebController(asyncio.get_running_loop())
    delivered = asyncio.Event()
    attempts: list[str] = []

    async def flaky_broadcast(payload):
        text = str(payload["text"])
        attempts.append(text)
        if text == "first":
            raise RuntimeError("transient broadcast failure")
        delivered.set()

    with patch.object(ctl, "broadcast", side_effect=flaky_broadcast):
        ctl._queue_transcript_broadcast({"text": "first", "isFinal": True}, True)
        ctl._queue_transcript_broadcast({"text": "second", "isFinal": True}, True)
        await asyncio.wait_for(delivered.wait(), timeout=1.0)
        task = ctl._transcript_broadcast_task
        if task is not None:
            await task

    assert attempts == ["first", "second"]


@pytest.mark.asyncio
async def test_control_broadcast_coalesces_latest_payload_per_event_type():
    ctl = ScriberWebController(asyncio.get_running_loop())
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    delivered: list[tuple[str, str]] = []

    async def slow_broadcast(payload):
        delivered.append((str(payload["type"]), str(payload["value"])))
        if len(delivered) == 1:
            first_started.set()
            await release_first.wait()

    with patch.object(ctl, "broadcast", side_effect=slow_broadcast):
        ctl._enqueue_control_broadcast({"type": "status", "value": "one"})
        await first_started.wait()
        ctl._enqueue_control_broadcast({"type": "status", "value": "two"})
        ctl._enqueue_control_broadcast({"type": "status", "value": "three"})
        ctl._enqueue_control_broadcast({"type": "input_warning", "value": "old"})
        ctl._enqueue_control_broadcast({"type": "input_warning", "value": "new"})
        release_first.set()
        task = ctl._control_broadcast_task
        assert task is not None
        await task

    assert delivered == [
        ("status", "one"),
        ("status", "three"),
        ("input_warning", "new"),
    ]


@pytest.mark.asyncio
async def test_audio_level_updates_overlay_without_ws_clients():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    ctl._session_id = "s1"
    ctl._is_listening = True
    ctl._overlay_audio_enabled = True

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch.object(ctl, "_enqueue_audio_broadcast") as enqueue_mock,
        patch("src.web_api.update_overlay_audio") as overlay_mock,
    ):
        ctl._on_audio_level(0.02, session_id="s1")
        await asyncio.sleep(0)

    overlay_mock.assert_called_once_with(0.02)
    enqueue_mock.assert_not_called()
    broadcast_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("boom"),
        provider_transport_error("openrouter_stt", "transcription", status=400, response_body="Invalid request"),
    ],
)
async def test_on_pipeline_done_persists_failed_live_session(failure):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    session_id = "failed-session"
    rec = _make_record(session_id)
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._active_provider = "openrouter_stt"
    expected_message = ctl._provider_user_error(failure, provider="openrouter_stt").message

    async def _boom():
        raise failure

    task = asyncio.create_task(_boom())
    await asyncio.sleep(0)
    ctl._pipeline_task = task

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()) as save_mock,
        patch("src.web_api.hide_recording_overlay"),
    ):
        ctl._on_pipeline_done(task, session_id=session_id)
        await asyncio.sleep(0.05)

    assert rec.status == "failed"
    assert ctl._current is None
    assert ctl._session_id is None
    assert rec in ctl._history
    save_mock.assert_awaited_once_with(rec)
    assert rec.content_text() == ""
    assert rec.step == expected_message


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["returned", "cancelled"])
async def test_on_pipeline_done_without_error_fails_session_and_unblocks_next_start(ending):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    session_id = "unrequested-end-session"
    rec = _make_record(session_id)
    rec.append_final_text("partial speech")
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._active_provider = "soniox"
    ctl._set_recording_state(web_api.RecordingState.INITIALIZING, context="test")
    ctl._set_recording_state(web_api.RecordingState.RECORDING, context="test")

    async def _run():
        if ending == "cancelled":
            await asyncio.Event().wait()

    task = asyncio.create_task(_run())
    ctl._pipeline_task = task
    await asyncio.sleep(0)
    if ending == "cancelled":
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()) as save_mock,
        patch("src.web_api.hide_recording_overlay"),
    ):
        ctl._on_pipeline_done(task, session_id=session_id)
        await asyncio.sleep(0.05)

    assert ctl._recording_state_machine.state is web_api.RecordingState.IDLE
    assert (ctl._current, ctl._session_id, ctl._is_listening) == (None, None, False)
    assert rec.status == "failed"
    assert rec.content_text() == "partial speech"
    assert rec.step == ctl._provider_user_error(RuntimeError("ended"), provider="soniox").message
    save_mock.assert_awaited_once_with(rec)
    errors = [call.args[0] for call in broadcast_mock.await_args_list if call.args[0].get("type") == "error"]
    assert [event.get("sessionId") for event in errors] == [session_id]

    # The next session must still enter INITIALIZING so its on_mic_ready edge
    # is accepted instead of being discarded as stale.
    ctl._set_recording_state(web_api.RecordingState.INITIALIZING, context="test")
    assert ctl._recording_state_machine.state is web_api.RecordingState.INITIALIZING


class _StopOkPipeline:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


class _StopOkNamedPipeline(_StopOkPipeline):
    service_name = "openai"


class _EmergencyPipelineTimeoutAfterNativeStop:
    def __init__(self, *, native_stop_confirmed: bool):
        self._native_stop_confirmed = native_stop_confirmed

    def native_audio_stop_confirmed(self) -> bool:
        return self._native_stop_confirmed

    async def stop(self):
        raise TimeoutError("synthetic downstream pipeline timeout")


def test_live_mic_same_controller_conflict_reports_incomplete_cleanup():
    controller_id = "controller-retained-cleanup"
    controller = types.SimpleNamespace(_audio_controller_id=controller_id)
    active = web_api.AudioAdmissionClaim(
        owner_kind="live_mic",
        owner_id="previous-session",
        controller_id=controller_id,
        state_version=7,
        lease_expires_at="2026-08-19T10:00:00Z",
        updated_at="2026-08-19T09:59:00Z",
    )

    info = web_api._live_mic_admission_conflict_info(controller, active)

    assert info.code == "recording_cleanup_pending"
    assert info.title == "Previous audio cleanup incomplete"
    assert "Another Scriber controller" not in info.message


@pytest.mark.asyncio
async def test_emergency_stop_clears_state_before_resuming_idle_prewarm(monkeypatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    session_id = "emergency-session"
    rec = _make_record(session_id)
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._is_stopping = True

    pipeline = _StopOkPipeline()
    ctl._pipeline = pipeline
    ctl._pipeline_task = asyncio.create_task(asyncio.sleep(10))
    resume_states: list[tuple[bool, object | None]] = []

    monkeypatch.setattr(
        ctl,
        "_resume_idle_mic_prewarm_after_capture",
        lambda: resume_states.append((ctl._is_stopping, getattr(ctl, "_live_mic_stop_owner", None))),
    )

    await ctl._emergency_stop_pipeline(session_id=session_id)

    assert pipeline.stopped is True
    assert ctl._is_listening is False
    assert ctl._is_stopping is False
    assert ctl._pipeline is None
    assert ctl._pipeline_task is None
    assert ctl._session_id is None
    assert ctl._current is None
    assert resume_states == [(False, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize("release_fails", [False, True], ids=["confirmed-release", "release-error"])
async def test_emergency_stop_retains_partial_speech_as_failed_record(monkeypatch, tmp_path, release_fails):
    web_api.db._close_all_connections()
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "transcripts.db")
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "audio.db")
    ctl._audio_admission_store.initialize()
    session_id = "emergency-partial-session"
    await web_api._claim_persistent_audio(ctl, owner_kind="live_mic", owner_id=session_id, heartbeat=False)
    rec = _make_record(session_id)
    rec.append_final_text("words before the outage")
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._active_provider = "soniox"
    ctl._pipeline = _StopOkPipeline()
    release = ctl._audio_admission_store.release
    if release_fails:
        monkeypatch.setattr(ctl._audio_admission_store, "release", MagicMock(side_effect=OSError("release failed")))

    try:
        with (
            patch.object(ctl, "broadcast", new=AsyncMock()),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()) as history_mock,
            patch.object(ctl, "_resume_idle_mic_prewarm_after_capture"),
        ):
            if release_fails:
                with pytest.raises(OSError, match="release failed"):
                    await ctl._emergency_stop_pipeline(session_id=session_id, failure_message="Soniox disconnected.")
                assert ctl._pending_live_mic_native_cleanup is not None
                monkeypatch.setattr(ctl._audio_admission_store, "release", release)
                assert await ctl._retry_live_mic_native_cleanup(session_id=session_id)
            else:
                assert await ctl._emergency_stop_pipeline(session_id=session_id, failure_message="Soniox disconnected.")
        assert ctl._current is None
        assert rec.status == "failed"
        assert rec.content_text() == "words before the outage"
        assert rec.step == "Soniox disconnected."
        assert ctl._history[0] is rec
        saved = web_api.db.get_transcript(session_id)
        assert saved is not None
        assert (saved["content"], saved["status"], saved["step"]) == (
            "words before the outage",
            "failed",
            "Soniox disconnected.",
        )
        history_mock.assert_awaited_once_with(record=rec, reason="pipeline_failed")
    finally:
        monkeypatch.setattr(ctl._audio_admission_store, "release", release)
        owner = web_api._audio_admission_owner(ctl)
        if owner.current is not None:
            await owner.release()
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1)
        ctl.shutdown()
        ctl.close_persistence_stores()


@pytest.mark.asyncio
async def test_emergency_stop_finishes_retention_despite_repeated_caller_cancellation(monkeypatch, tmp_path):
    web_api.db._close_all_connections()
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "transcripts.db")
    ctl = ScriberWebController(asyncio.get_running_loop())
    rec = _make_record("cancelled-emergency-waiter")
    rec.append_final_text("retained despite cancellation")
    ctl._current, ctl._session_id, ctl._is_listening = rec, rec.id, True
    ctl._pipeline = _StopOkPipeline()
    save_entered, allow_save = asyncio.Event(), asyncio.Event()
    save = ctl._save_transcript_to_db_async

    async def gated_save(record):
        save_entered.set()
        await allow_save.wait()
        return await save(record)

    monkeypatch.setattr(ctl, "_save_transcript_to_db_async", gated_save)
    monkeypatch.setattr(ctl, "_resume_idle_mic_prewarm_after_capture", MagicMock())
    task = asyncio.create_task(ctl._emergency_stop_pipeline(session_id=rec.id))
    try:
        await asyncio.wait_for(save_entered.wait(), 2)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        allow_save.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        saved = web_api.db.get_transcript(rec.id)
        assert saved is not None
        assert saved["content"] == "retained despite cancellation"
        assert saved["status"] == "failed"
    finally:
        allow_save.set()
        await asyncio.gather(task, return_exceptions=True)
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1)
        ctl.shutdown()
        ctl.close_persistence_stores()


class _StopRaisesProviderTextPipeline:
    async def stop(self):
        # The pipeline re-raises the provider's terminal error text.
        raise RuntimeError("provider echoed 'vertrauliche Worte'")


@pytest.mark.asyncio
async def test_emergency_stop_logs_only_the_stop_error_type():
    from loguru import logger

    ctl = ScriberWebController(asyncio.get_running_loop())
    session_id = "emergency-log-session"
    ctl._current = _make_record(session_id)
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = _StopRaisesProviderTextPipeline()
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="DEBUG")
    try:
        with (
            patch.object(ctl, "broadcast", new=AsyncMock()),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
            patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()),
            patch.object(ctl, "_resume_idle_mic_prewarm_after_capture"),
        ):
            await ctl._emergency_stop_pipeline(session_id=session_id)
    finally:
        logger.remove(sink)

    assert any("Emergency stop warning: RuntimeError" in message for message in messages)
    assert not any("vertrauliche" in message for message in messages)


@pytest.mark.asyncio
async def test_emergency_stop_releases_claim_when_native_audio_stopped_before_pipeline_timeout(
    monkeypatch,
    tmp_path,
):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    ctl = ScriberWebController(loop)
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "emergency-native-stopped.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_controller_id = "controller-emergency-native-stopped"

    session_id = "emergency-native-stopped-session"
    await web_api._claim_persistent_audio(
        ctl,
        owner_kind="live_mic",
        owner_id=session_id,
        heartbeat=False,
    )
    ctl._current = _make_record(session_id)
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = _EmergencyPipelineTimeoutAfterNativeStop(native_stop_confirmed=True)
    ctl._pipeline_task = None

    replacement_claim = None
    try:
        stopped = await ctl._emergency_stop_pipeline(session_id=session_id)

        assert stopped is True
        assert ctl._persistent_audio_claim is None
        assert ctl._audio_admission_store.active() is None

        replacement_claim = await web_api._claim_persistent_audio(
            ctl,
            owner_kind="live_mic",
            owner_id="replacement-live-session",
            heartbeat=False,
        )
        assert replacement_claim.owner_id == "replacement-live-session"
    finally:
        current_claim = web_api._audio_admission_owner(ctl).current
        if current_claim is not None:
            await web_api._release_persistent_audio(ctl, current_claim)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_emergency_stop_retains_claim_when_native_audio_stop_is_unconfirmed(
    monkeypatch,
    tmp_path,
):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    ctl = ScriberWebController(loop)
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "emergency-native-unconfirmed.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_controller_id = "controller-emergency-native-unconfirmed"

    session_id = "emergency-native-unconfirmed-session"
    claim = await web_api._claim_persistent_audio(
        ctl,
        owner_kind="live_mic",
        owner_id=session_id,
        heartbeat=False,
    )
    ctl._current = _make_record(session_id)
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = _EmergencyPipelineTimeoutAfterNativeStop(native_stop_confirmed=False)
    ctl._pipeline_task = None

    try:
        stopped = await ctl._emergency_stop_pipeline(session_id=session_id)

        assert stopped is False
        assert ctl._persistent_audio_claim == claim
        assert ctl._audio_admission_store.active() == claim
        with pytest.raises(web_api.AudioAdmissionConflict):
            await web_api._claim_persistent_audio(
                ctl,
                owner_kind="live_mic",
                owner_id="blocked-replacement-session",
                heartbeat=False,
            )
    finally:
        current_claim = web_api._audio_admission_owner(ctl).current
        if current_claim is not None:
            await web_api._release_persistent_audio(ctl, current_claim)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_completed_live_mic_session_is_persisted_and_searchable(monkeypatch, tmp_path):
    db_path = tmp_path / "transcripts.db"
    web_api.db._close_all_connections()
    if hasattr(web_api.db._thread_local, "conn"):
        web_api.db._thread_local.conn = None
    monkeypatch.setattr(web_api.db, "_DB_PATH", db_path)
    web_api.db.init_database()

    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    session_id = "persisted-live-session"
    rec = _make_record(session_id)
    rec.title = "Live Mic Persistence Smoke"
    rec.append_final_text("persisted live history smoke text")

    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = _StopOkNamedPipeline()
    ctl._pipeline_task = None

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        stop_error = await ctl.stop_listening()

    assert stop_error is None
    assert rec.status == "completed"
    assert rec in ctl._history

    listed = await ctl.list_transcripts(transcript_type="mic", include_content=False)
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == session_id
    assert listed["items"][0]["status"] == "completed"
    assert listed["items"][0]["preview"] == "persisted live history smoke text"

    detail = await ctl.get_transcript(session_id)
    assert detail is not None
    assert detail["content"] == "persisted live history smoke text"
    assert detail["summaryStatus"] == "idle"

    searched = web_api.db.search_transcript_metadata("persisted live history", transcript_type="mic")
    assert searched["total"] == 1
    assert searched["items"][0]["id"] == session_id

    payloads = [call.args[0] for call in broadcast_mock.await_args_list if call.args]
    assert any(payload.get("type") == "session_finished" for payload in payloads)
    assert any(
        payload.get("type") == "history_updated"
        and payload.get("transcriptId") == session_id
        and payload.get("transcriptType") == "mic"
        and payload.get("status") == "completed"
        for payload in payloads
    )


class _StopFailPipeline:
    service_name = "azure_mai"

    async def stop(self):
        raise RuntimeError(
            "azure mai error: Azure MAI transcription failed (503): "
            "MAI service returned an error: ServiceUnavailable - no healthy upstream"
        )


class _StopFailAfterNativeStopPipeline(_StopFailPipeline):
    def native_audio_stop_confirmed(self) -> bool:
        return True


class _QuietTimeoutPipeline:
    service_name = "azure_mai"

    def __init__(self):
        self.timeout_secs = None

    def audio_diagnostics(self):
        return {
            "audioLevelSampleCount": 12,
            "maxObservedRms": 0.0001,
            "speechObserved": False,
        }

    async def stop(self, timeout_secs=None):
        self.timeout_secs = timeout_secs
        raise RuntimeError(f"Transcription did not finish within {timeout_secs:g} seconds.")


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_speech", ["", "Already recognized speech."])
async def test_stop_listening_marks_failed_when_stop_raises(retained_speech, failed_session_database):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    session_id = "stop-fail-session"
    rec = _make_record(session_id)
    rec.append_final_text(retained_speech)
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = _StopFailPipeline()
    ctl._pipeline_task = None

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        stop_error = await ctl.stop_listening()

    error_payloads = [
        call.args[0] for call in broadcast_mock.await_args_list if call.args and call.args[0].get("type") == "error"
    ]

    assert rec.status == "failed"
    assert stop_error is not None
    assert stop_error.provider == "azure_mai"
    assert stop_error.code == "ServiceUnavailable"
    assert error_payloads
    assert (
        error_payloads[-1]["message"]
        == "Microsoft MAI Transcribe is temporarily unavailable. Retry shortly; if it repeats, check the Azure region and service status."
    )
    assert error_payloads[-1]["provider"] == "azure_mai"
    assert error_payloads[-1]["providerLabel"] == "Microsoft MAI Transcribe"
    assert error_payloads[-1]["category"] == "transient_provider"
    assert error_payloads[-1]["code"] == "ServiceUnavailable"
    assert rec.content_text() == retained_speech
    assert rec.step == error_payloads[-1]["message"]
    saved = failed_session_database.get_transcript(rec.id)
    assert saved is not None
    assert saved["content"] == retained_speech
    assert saved["step"] == rec.step
    assert ctl._status == "Error"
    assert rec in ctl._history
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.fixture
def failed_session_database(monkeypatch, tmp_path):
    # Other lifecycle tests temporarily rebind the database. Retire their
    # memoized connections so both the worker write and this read use one DB.
    web_api.db._close_all_connections()
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "transcripts.db")
    web_api.db.init_database()
    try:
        yield web_api.db
    finally:
        web_api.db._close_all_connections()


@pytest.mark.asyncio
async def test_stop_listening_releases_claim_after_confirmed_native_stop_even_when_provider_stop_fails(
    monkeypatch,
    tmp_path,
):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    ctl = ScriberWebController(loop)
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "provider-stop-after-native-stop.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_controller_id = "controller-provider-stop-after-native-stop"

    session_id = "provider-stop-after-native-stop-session"
    await web_api._claim_persistent_audio(
        ctl,
        owner_kind="live_mic",
        owner_id=session_id,
        heartbeat=False,
    )
    rec = _make_record(session_id)
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = _StopFailAfterNativeStopPipeline()
    ctl._pipeline_task = None

    try:
        with (
            patch.object(ctl, "broadcast", new=AsyncMock()),
            patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
            patch("src.web_api.show_transcribing_overlay"),
            patch("src.web_api.hide_recording_overlay"),
        ):
            stop_error = await ctl.stop_listening()

        assert stop_error is not None
        assert ctl._persistent_audio_claim is None
        assert ctl._audio_admission_store.active() is None

        replacement = await web_api._claim_persistent_audio(
            ctl,
            owner_kind="live_mic",
            owner_id="replacement-after-provider-stop-failure",
            heartbeat=False,
        )
        assert replacement.owner_id == "replacement-after-provider-stop-failure"
    finally:
        current_claim = web_api._audio_admission_owner(ctl).current
        if current_claim is not None:
            await web_api._release_persistent_audio(ctl, current_claim)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_stop_listening_suppresses_timeout_after_quiet_recording(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setenv("SCRIBER_LIVE_MIC_SILENT_STOP_TIMEOUT_SEC", "2")
    ctl = ScriberWebController(loop)

    session_id = "quiet-timeout-session"
    rec = _make_record(session_id)
    pipeline = _QuietTimeoutPipeline()
    ctl._current = rec
    ctl._session_id = session_id
    ctl._is_listening = True
    ctl._pipeline = pipeline
    ctl._pipeline_task = None

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()),
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        stop_error = await ctl.stop_listening()

    error_payloads = [
        call.args[0] for call in broadcast_mock.await_args_list if call.args and call.args[0].get("type") == "error"
    ]

    assert stop_error is None
    assert pipeline.timeout_secs == 2.0
    assert rec.status == "completed"
    assert "[Error]" not in rec.content
    assert not error_payloads
    assert ctl._status == "Stopped"
    assert rec in ctl._history


class _SlowStopPipeline:
    service_name = "openai"

    def __init__(self):
        self.stop_gate = asyncio.Event()

    async def stop(self):
        await self.stop_gate.wait()


class _LateReadyPipeline:
    service_name = "openai"
    instances: list[_LateReadyPipeline] = []

    def __init__(self, *_, on_mic_ready=None, **__):
        self.on_mic_ready = on_mic_ready
        self.allow_stop = asyncio.Event()
        self.stop_gate = asyncio.Event()
        type(self).instances.append(self)

    async def start(self):
        await self.stop_gate.wait()

    async def stop(self):
        await self.allow_stop.wait()
        self.stop_gate.set()


class _PrewarmAwarePipeline:
    service_name = "openai"
    instances: list[_PrewarmAwarePipeline] = []

    def __init__(self, *_, mic_prewarm_manager=None, **kwargs):
        self.mic_prewarm_manager = mic_prewarm_manager
        self.text_injection_enabled = kwargs.get("text_injection_enabled")
        self.execution_route = kwargs.get("execution_route")
        self.speechmatics_capture_time_wav_enabled = kwargs.get("speechmatics_capture_time_wav_enabled")
        self.stop_gate = asyncio.Event()
        type(self).instances.append(self)

    async def start(self):
        await self.stop_gate.wait()

    async def stop(self):
        self.stop_gate.set()


class _EarlyFailingPrewarmPipeline(_PrewarmAwarePipeline):
    async def start(self):
        raise RuntimeError("synthetic provider initialization failure")


@pytest.mark.asyncio
@pytest.mark.parametrize("diagnostics_fail", [False, True])
async def test_pipeline_error_diagnostics_never_prevent_notification_and_emergency_stop(
    monkeypatch, tmp_path, diagnostics_fail
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    web_api.db._close_all_connections()
    monkeypatch.setattr(web_api.db, "_DB_PATH", tmp_path / "lifecycle.db")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._mic_prewarm = _FakeRustMicPrewarmManager()

    class PipelineWithDiagnostics(_PrewarmAwarePipeline):
        def __init__(self, *args, on_error=None, **kwargs):
            super().__init__(*args, **kwargs)
            self.on_error = on_error

        def last_error_diagnostics(self):
            if diagnostics_fail:
                raise RuntimeError("PRIVATE_DIAGNOSTICS_ERROR")
            return {
                "error_type": "RuntimeError",
                "error_stack": ["src.microphone:start:938"],
                "audio_start": {"prewarmAdopted": True, "framePipeLiveFramesRead": 0},
            }

    with (
        patch("src.web_api.ScriberPipeline", PipelineWithDiagnostics),
        patch.object(ctl, "_select_available_provider", return_value="azure_mai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast,
        patch.object(ctl, "_emergency_stop_pipeline", new=AsyncMock()) as emergency_stop,
        patch.object(ctl, "_emit_workflow_event") as emit_event,
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await ctl.start_listening()
        pipeline = ctl._pipeline
        session_id = ctl._session_id
        pipeline.on_error(
            "Error processing frame: Microphone initialization failed: "
            "Rust audio capture did not deliver a first live frame in time"
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        errors = [call.args[0] for call in broadcast.await_args_list if call.args[0].get("type") == "error"]
        assert len(errors) == 1
        assert errors[0]["title"] == "Microphone error"
        emergency_stop.assert_awaited_once_with(session_id=session_id, failure_message=errors[0]["message"])
        event = next(
            call.kwargs for call in emit_event.call_args_list if call.kwargs["event"] == "pipeline.audio.failed"
        )
        assert event["stage"] == "audio_start"
        assert event["component"] == "microphone"
        assert event["provider"] == "azure_mai"
        assert event["meta"]["provider_error_code"] == "rustFirstLiveFrameTimeout"
        if diagnostics_fail:
            assert event["meta"]["error_type"] == "ProviderErrorFrame"
        else:
            assert event["meta"]["error_stack"] == ["src.microphone:start:938"]
            assert event["meta"]["audio_start"]["framePipeLiveFramesRead"] == 0
        assert "PRIVATE_DIAGNOSTICS_ERROR" not in json.dumps(event["meta"])

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()
    web_api.db._close_all_connections()


@pytest.mark.asyncio
async def test_start_listening_missing_provider_key_returns_error_without_history(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "soniox")
    monkeypatch.setattr(web_api.Config, "SONIOX_API_KEY", "")
    ctl = ScriberWebController(loop)

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()) as broadcast_mock,
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.ScriberPipeline") as pipeline_mock,
        patch("src.web_api.show_initializing_overlay") as show_initializing_mock,
    ):
        info = await ctl.start_listening()
        await asyncio.sleep(0)

    assert info is not None
    assert info.code == "missing_api_key"
    assert info.provider == "soniox"
    assert ctl.get_state()["recordingState"] == "idle"
    assert ctl._current is None
    assert ctl._pipeline_task is None
    assert ctl._history == []
    assert ctl._live_mic_start_in_progress_generation is None
    assert ctl._hot_path_tracers == {}
    pipeline_mock.assert_not_called()
    show_initializing_mock.assert_not_called()

    payloads = [call.args[0] for call in broadcast_mock.await_args_list if call.args]
    assert any(
        payload.get("type") == "error"
        and payload.get("provider") == "soniox"
        and payload.get("code") == "missing_api_key"
        for payload in payloads
    )


@pytest.mark.asyncio
async def test_emergency_stop_does_not_race_a_stop_already_in_progress():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    session_id = "normal-stop-owns-session"
    pipeline = _StopOkPipeline()
    ctl._session_id = session_id
    ctl._pipeline = pipeline
    ctl._is_listening = False
    ctl._is_stopping = True
    ctl._live_mic_stop_owner = object()

    await ctl._emergency_stop_pipeline(session_id=session_id)

    assert pipeline.stopped is False
    assert ctl._pipeline is pipeline
    assert ctl._session_id == session_id
    assert ctl._is_stopping is True


@pytest.mark.asyncio
async def test_stale_emergency_cleanup_releases_only_its_captured_audio_claim():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    session_id = "emergency-old-session"
    stop_started = asyncio.Event()
    allow_stop = asyncio.Event()

    class _BarrierPipeline:
        async def stop(self):
            stop_started.set()
            await allow_stop.wait()

    class _RecordingStore:
        def __init__(self):
            self.released = []

        def release(self, claim):
            self.released.append(claim)
            return True

    old_claim = web_api.AudioAdmissionClaim(
        owner_kind="live_mic",
        owner_id=session_id,
        controller_id="controller-emergency",
        state_version=1,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-07-16T00:00:00Z",
    )
    new_claim = web_api.AudioAdmissionClaim(
        owner_kind="live_mic",
        owner_id="new-session",
        controller_id="controller-emergency",
        state_version=2,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-07-16T00:00:01Z",
    )
    store = _RecordingStore()
    ctl._audio_admission_store = store
    ctl._audio_controller_id = old_claim.controller_id
    ctl._persistent_audio_claim = old_claim
    ctl._session_id = session_id
    ctl._current = _make_record(session_id)
    ctl._pipeline = _BarrierPipeline()
    ctl._pipeline_task = None
    ctl._is_listening = True

    task = asyncio.create_task(ctl._emergency_stop_pipeline(session_id=session_id))
    await asyncio.wait_for(stop_started.wait(), timeout=1.0)
    assert ctl._is_stopping is True

    # Simulate a stale reference arriving from an external supervisor. Owner
    # release must refuse the captured claim once the controller seam points at
    # a replacement, rather than touching either lease out of order.
    ctl._persistent_audio_claim = new_claim
    allow_stop.set()
    await asyncio.wait_for(task, timeout=1.0)

    assert store.released == []
    assert ctl._persistent_audio_claim == new_claim
    assert ctl._is_stopping is False


@pytest.mark.asyncio
async def test_start_listening_does_not_wait_for_overlay_shell_ipc(monkeypatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    _PrewarmAwarePipeline.instances.clear()
    overlay_started = threading.Event()
    overlay_release = threading.Event()

    def slow_overlay_show(*, owner_id=None) -> None:
        overlay_started.set()
        assert overlay_release.wait(timeout=2.0)

    with (
        patch("src.web_api.ScriberPipeline", _PrewarmAwarePipeline),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()),
        patch("src.web_api.show_initializing_overlay", side_effect=slow_overlay_show),
        patch("src.web_api.show_recording_overlay"),
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        start_task = asyncio.create_task(ctl.start_listening())
        assert await asyncio.to_thread(overlay_started.wait, 1.0)
        try:
            await asyncio.wait_for(asyncio.shield(start_task), timeout=1.0)
        finally:
            overlay_release.set()
            if not start_task.done():
                await start_task

        assert ctl._pipeline_task is not None

        if ctl._overlay_tasks:
            await asyncio.wait_for(
                asyncio.gather(*list(ctl._overlay_tasks), return_exceptions=True),
                timeout=1.0,
            )

        pipeline = _PrewarmAwarePipeline.instances[-1]
        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.parametrize(
    ("candidate_flag", "expected_implementation", "expected_enabled"),
    [
        ("0", "python_reserved_wav_header_v1", False),
        ("1", "wav_pcm16_file_v1", True),
    ],
)
@pytest.mark.asyncio
async def test_live_speechmatics_freezes_exact_production_wav_route(
    monkeypatch,
    candidate_flag,
    expected_implementation,
    expected_enabled,
):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    _PrewarmAwarePipeline.instances.clear()
    monkeypatch.delenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL", raising=False)
    monkeypatch.setenv(
        "SCRIBER_SPEECHMATICS_CAPTURE_TIME_WAV",
        candidate_flag,
    )

    with (
        patch("src.web_api.ScriberPipeline", _PrewarmAwarePipeline),
        patch.object(
            ctl,
            "_select_available_provider",
            return_value="speechmatics_async",
        ),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        await ctl.start_listening()
        pipeline = _PrewarmAwarePipeline.instances[-1]
        route = pipeline.execution_route

        assert route["model"] == "batch-v2"
        assert route["provider_route"] == "batch_v2"
        assert route["audio_input_format"] == "wav_pcm16"
        assert route["audio_input_format_verified"] is True
        assert route["audio_selection_mode"] == "generated"
        assert route["audio_preparation_implementation"] == expected_implementation
        assert pipeline.speechmatics_capture_time_wav_enabled is expected_enabled
        assert route["provider_audio_capability_id"] == "speechmatics_async:batch_v2:enhanced"
        assert route["provider_audio_capability_revision"]
        assert (
            route["provider_endpoint_sha256"]
            == hashlib.sha256(web_api.SPEECHMATICS_BATCH_DEFAULT_BASE_URL.rstrip("/").encode("utf-8")).hexdigest()
        )

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_late_mic_ready_is_ignored_while_stop_is_in_progress():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    _LateReadyPipeline.instances.clear()

    with (
        patch.object(web_api.Config, "DEFAULT_STT_SERVICE", "soniox"),
        patch.object(web_api.Config, "SONIOX_API_KEY", "test-key"),
        patch("src.web_api.ScriberPipeline", _LateReadyPipeline),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay") as show_recording_mock,
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        await ctl.start_listening()
        pipeline = _LateReadyPipeline.instances[-1]

        stop_task = asyncio.create_task(ctl.stop_listening())
        for _ in range(50):
            if ctl._is_stopping:
                break
            await asyncio.sleep(0.01)
        assert ctl._is_stopping is True

        pipeline.on_mic_ready()
        await asyncio.sleep(0.05)

        assert ctl.get_state()["recordingState"] == "finalizing"
        show_recording_mock.assert_not_called()

        pipeline.allow_stop.set()
        await stop_task

    assert ctl.get_state()["recordingState"] == "idle"


@pytest.mark.asyncio
async def test_start_listening_passes_idle_prewarm_without_closing_it(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "soniox")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", True, raising=False)
    monkeypatch.setattr(web_api.Config, "SONIOX_API_KEY", "test-key")
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()
    _PrewarmAwarePipeline.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    monkeypatch.setattr(ctl, "_validate_live_provider_ready", lambda _provider: None)
    await _wait_for_prewarm_task(ctl)
    manager = _FakeRustMicPrewarmManager.instances[-1]

    with (
        patch("src.web_api.ScriberPipeline", _PrewarmAwarePipeline),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await ctl.start_listening()

        pipeline = _PrewarmAwarePipeline.instances[-1]

        assert pipeline.mic_prewarm_manager is manager
        assert manager.pause_calls == 0

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_mic_watchdog_log_is_compact_while_snapshot_keeps_full_diagnostics(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "0")

    ctl = ScriberWebController(asyncio.get_running_loop())
    events: list[dict[str, object]] = []
    monkeypatch.setattr(
        ctl,
        "_emit_workflow_event",
        lambda **payload: events.append(payload),
    )
    diagnostics = {
        "configured": True,
        "engine": "rust-wasapi",
        "active": False,
        "hasStream": False,
        "healthRestartCount": 2,
        "lastStartSuccess": False,
        "recentEvents": [{"event": "start_failed", "secretDetail": "not-for-the-log-message"}],
    }

    ctl._log_mic_watchdog_warning(
        "Idle microphone watchdog could not verify prewarm stream",
        diagnostics=diagnostics,
    )

    assert len(events) == 1
    event = events[0]
    assert event["message"] == (
        "Idle microphone watchdog could not verify prewarm stream"
        " · engine=rust-wasapi · active=no · stream=no · restarts=2"
    )
    assert "recentEvents" not in str(event["message"])
    assert event["meta"] == {
        "engine": "rust-wasapi",
        "configured": True,
        "active": False,
        "hasStream": False,
        "lastStartSuccess": False,
        "restartCount": 2,
    }
    assert ctl.get_audio_diagnostics()["watchdog"]["lastWarning"]["diagnostics"] == diagnostics

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_first_live_start_confirms_audio_before_pipeline_runtime_import(monkeypatch):
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()
    event_loop_thread = threading.get_ident()
    import_started = threading.Event()
    prewarm_started = threading.Event()
    import_threads: list[int] = []
    prewarm_threads: list[int] = []

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api, "ScriberPipeline", None)

    def load_runtime():
        if web_api.ScriberPipeline is not None:
            return web_api.ScriberPipeline
        import_threads.append(threading.get_ident())
        import_started.set()
        assert prewarm_started.is_set()
        assert manager.active is True
        web_api.ScriberPipeline = _PrewarmAwarePipeline
        return _PrewarmAwarePipeline

    original_resume = manager.resume_after_active_capture

    def start_prewarm(*, temporary=False, prebuffer_ms=None):
        prewarm_threads.append(threading.get_ident())
        prewarm_started.set()
        return original_resume(
            temporary=temporary,
            prebuffer_ms=prebuffer_ms,
        )

    monkeypatch.setattr(manager, "resume_after_active_capture", start_prewarm)

    with (
        patch("src.web_api._load_scriber_pipeline_runtime", side_effect=load_runtime),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await asyncio.wait_for(ctl.start_listening(), timeout=2.0)

        assert import_threads and import_threads[0] != event_loop_thread
        assert prewarm_threads and prewarm_threads[0] != event_loop_thread
        assert import_started.is_set()
        assert manager.last_prebuffer_ms == 6000
        assert manager.temporary is True
        pipeline = _PrewarmAwarePipeline.instances[-1]
        assert pipeline.mic_prewarm_manager is manager

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_warm_live_start_does_not_submit_runtime_loader_to_threadpool(monkeypatch):
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._mic_prewarm = _FakeRustMicPrewarmManager()
    _PrewarmAwarePipeline.instances.clear()
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api, "ScriberPipeline", _PrewarmAwarePipeline)
    original_to_thread = asyncio.to_thread
    submitted_functions: list[object] = []

    async def tracking_to_thread(function, *args, **kwargs):
        submitted_functions.append(function)
        return await original_to_thread(function, *args, **kwargs)

    loader = MagicMock(return_value=_PrewarmAwarePipeline)
    monkeypatch.setattr(web_api.asyncio, "to_thread", tracking_to_thread)

    with (
        patch("src.web_api._load_scriber_pipeline_runtime", loader),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await ctl.start_listening()
        assert loader.call_count == 1
        assert loader not in submitted_functions

        pipeline = _PrewarmAwarePipeline.instances[-1]
        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("webcam", [False, True])
async def test_cold_runtime_failure_releases_claim_and_stops_unretained_prewarm(
    monkeypatch,
    tmp_path,
    webcam,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "MIC_POST_RECORDING_PREWARM_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager
    manager.webcam_mic = webcam
    if webcam:
        monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120)

    def fail_runtime_import():
        raise RuntimeError("synthetic pipeline import failure")

    with (
        patch(
            "src.web_api._load_scriber_pipeline_runtime",
            side_effect=fail_runtime_import,
        ),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
        pytest.raises(RuntimeError, match="synthetic pipeline import failure"),
    ):
        await ctl.start_listening()

    assert manager.resume_calls == 1
    assert manager.stop_calls == 1
    assert manager.stop_reasons == ["live_mic_cold_start_failed"]
    assert manager.active is False
    assert ctl._persistent_audio_claim is None
    assert ctl._is_listening is False
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_early_pipeline_failure_releases_claim_and_temporary_prewarm(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "MIC_POST_RECORDING_PREWARM_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager

    def load_runtime():
        web_api.ScriberPipeline = _EarlyFailingPrewarmPipeline
        return _EarlyFailingPrewarmPipeline

    with (
        patch(
            "src.web_api._load_scriber_pipeline_runtime",
            side_effect=load_runtime,
        ),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_schedule_transcript_save"),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        await ctl.start_listening()
        pipeline_task = ctl._pipeline_task
        assert pipeline_task is not None
        await asyncio.gather(pipeline_task, return_exceptions=True)
        for _ in range(100):
            if ctl._pipeline_task is None and ctl._persistent_audio_claim is None:
                break
            await asyncio.sleep(0.01)

    assert manager.resume_calls == 1
    assert manager.stop_calls == 1
    assert manager.stop_reasons == ["live_mic_pipeline_ended_before_audio_cleanup"]
    assert manager.active is False
    assert ctl._persistent_audio_claim is None
    assert ctl._is_listening is False
    assert ctl._is_stopping is False
    assert ctl._pipeline is None
    assert ctl._pipeline_task is None
    assert ctl._session_id is None
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
@pytest.mark.usefixtures("failed_session_database")
@pytest.mark.parametrize("blocked_phase", ["prewarm", "import"])
async def test_explicit_stop_during_cold_start_aborts_before_provider_activation(monkeypatch, blocked_phase):
    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()
    phase_started = threading.Event()
    finish_phase = threading.Event()

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "MIC_POST_RECORDING_PREWARM_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setattr(web_api, "ScriberPipeline", None)

    def wait_if_selected(phase):
        if blocked_phase == phase:
            phase_started.set()
            assert finish_phase.wait(timeout=1.0)

    resume = manager.resume_after_active_capture

    def start_prewarm(**kwargs):
        wait_if_selected("prewarm")
        return resume(**kwargs)

    monkeypatch.setattr(manager, "resume_after_active_capture", start_prewarm)

    def load_runtime():
        if web_api.ScriberPipeline is not None:
            return web_api.ScriberPipeline
        wait_if_selected("import")
        web_api.ScriberPipeline = _PrewarmAwarePipeline
        return _PrewarmAwarePipeline

    with (
        patch("src.web_api._load_scriber_pipeline_runtime", side_effect=load_runtime) as loader,
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
        patch("src.web_api.show_transcribing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        start_task = asyncio.create_task(ctl.start_listening())
        assert await asyncio.wait_for(
            asyncio.to_thread(phase_started.wait, 1.0),
            timeout=1.5,
        )

        outcome = ctl.request_async_stop_listening()
        queued_stop = ctl._background_stop_task
        assert outcome == {
            "stopAccepted": True,
            "stopScheduled": True,
            "alreadyFinalizing": False,
            "alreadyStopped": False,
        }
        assert queued_stop is not None

        finish_phase.set()
        await asyncio.wait_for(start_task, timeout=2.0)
        await asyncio.wait_for(asyncio.shield(queued_stop), timeout=2.0)

    if blocked_phase == "prewarm":
        loader.assert_not_called()
    assert _PrewarmAwarePipeline.instances == []
    assert manager.stop_reasons == ["live_mic_cold_start_failed"]
    assert ctl._persistent_audio_claim is None
    assert ctl._is_listening is False
    assert ctl._is_stopping is False
    assert ctl._session_id is None
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_explicit_stop_during_initial_audio_conflict_lookup_cancels_start(
    monkeypatch,
):
    ctl = ScriberWebController(asyncio.get_running_loop())
    lookup_started = asyncio.Event()
    finish_lookup = asyncio.Event()

    async def delayed_conflict_lookup(_controller):
        lookup_started.set()
        await finish_lookup.wait()
        return None

    with patch(
        "src.web_api._live_mic_audio_conflict",
        side_effect=delayed_conflict_lookup,
    ):
        start_task = asyncio.create_task(ctl.start_listening())
        await asyncio.wait_for(lookup_started.wait(), timeout=1.0)

        outcome = ctl.request_async_stop_listening()
        queued_stop = ctl._background_stop_task
        assert outcome == {
            "stopAccepted": True,
            "stopScheduled": True,
            "alreadyFinalizing": False,
            "alreadyStopped": False,
        }
        assert queued_stop is not None

        finish_lookup.set()
        await asyncio.wait_for(start_task, timeout=1.0)
        await asyncio.wait_for(asyncio.shield(queued_stop), timeout=1.0)

    assert ctl._live_mic_start_in_progress_generation is None
    assert ctl._persistent_audio_claim is None
    assert ctl._pipeline is None
    assert ctl._is_listening is False
    assert ctl._session_id is None
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_live_start_trace_exists_before_first_audio_conflict_lookup():
    ctl = ScriberWebController(asyncio.get_running_loop())
    observed_snapshot: dict = {}

    async def inspect_trace_before_lookup(_controller):
        with ctl._hot_path_lock:
            assert len(ctl._hot_path_tracers) == 1
            tracer = next(iter(ctl._hot_path_tracers.values()))
            observed_snapshot.update(tracer.snapshot())
        raise RuntimeError("stop after inspecting trace boundary")

    with (
        patch(
            "src.web_api._live_mic_audio_conflict",
            side_effect=inspect_trace_before_lookup,
        ),
        pytest.raises(RuntimeError, match="trace boundary"),
    ):
        await ctl.start_listening()

    assert observed_snapshot["markerNames"] == [
        "activation_received",
        "button_received",
        "start_request_dispatched",
        "controller_accepted",
    ]
    assert ctl._hot_path_tracers == {}
    assert ctl._live_mic_start_in_progress_generation is None
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_explicit_stop_during_audio_claim_cancels_before_pipeline_construction(
    monkeypatch,
):
    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()
    claim_started = asyncio.Event()
    finish_claim = asyncio.Event()

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "MIC_POST_RECORDING_PREWARM_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setattr(web_api, "ScriberPipeline", _PrewarmAwarePipeline)

    async def delayed_claim(*_args, **_kwargs):
        claim_started.set()
        await finish_claim.wait()
        return None

    with (
        patch("src.web_api._live_mic_audio_conflict", new=AsyncMock(return_value=None)),
        patch("src.web_api._claim_persistent_audio", side_effect=delayed_claim),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        start_task = asyncio.create_task(ctl.start_listening())
        await asyncio.wait_for(claim_started.wait(), timeout=1.0)

        outcome = ctl.request_async_stop_listening()
        queued_stop = ctl._background_stop_task
        assert outcome["stopScheduled"] is True
        assert outcome["alreadyStopped"] is False
        assert queued_stop is not None

        finish_claim.set()
        await asyncio.wait_for(start_task, timeout=1.0)
        await asyncio.wait_for(asyncio.shield(queued_stop), timeout=1.0)

    assert _PrewarmAwarePipeline.instances == []
    assert ctl._live_mic_start_in_progress_generation is None
    assert ctl._persistent_audio_claim is None
    assert ctl._pipeline is None
    assert ctl._is_listening is False
    assert ctl._session_id is None
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_second_toggle_during_cold_start_aborts_before_provider_activation(
    monkeypatch,
):
    ctl = ScriberWebController(asyncio.get_running_loop())
    # This is an intentional second toggle rather than a duplicate Windows
    # hotkey edge, so exercise behavior after the product's debounce grace.
    ctl._live_toggle_start_grace_seconds = 0.0
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()
    import_started = threading.Event()
    finish_import = threading.Event()

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "MIC_POST_RECORDING_PREWARM_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setattr(web_api, "ScriberPipeline", None)

    def load_runtime():
        import_started.set()
        assert finish_import.wait(timeout=1.0)
        web_api.ScriberPipeline = _PrewarmAwarePipeline
        return _PrewarmAwarePipeline

    with (
        patch("src.web_api._load_scriber_pipeline_runtime", side_effect=load_runtime),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        start_task = asyncio.create_task(ctl.start_listening())
        assert await asyncio.wait_for(
            asyncio.to_thread(import_started.wait, 1.0),
            timeout=1.5,
        )

        await ctl.toggle_listening()
        queued_stop = ctl._background_stop_task
        assert queued_stop is not None
        finish_import.set()
        await asyncio.wait_for(start_task, timeout=2.0)
        await asyncio.wait_for(asyncio.shield(queued_stop), timeout=2.0)

    assert _PrewarmAwarePipeline.instances == []
    assert manager.stop_reasons == ["live_mic_cold_start_failed"]
    assert ctl._persistent_audio_claim is None
    assert ctl._is_listening is False
    assert ctl._session_id is None
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_shutdown_during_cold_start_drains_transition_without_starting_pipeline(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(
        web_api.Config,
        "MIC_POST_RECORDING_PREWARM_SECONDS",
        0.0,
        raising=False,
    )
    monkeypatch.setattr(web_api, "ScriberPipeline", None)
    ctl = ScriberWebController(asyncio.get_running_loop())
    manager = _FakeRustMicPrewarmManager()
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()
    import_started = threading.Event()
    finish_import = threading.Event()

    def load_runtime():
        import_started.set()
        assert finish_import.wait(timeout=1.0)
        web_api.ScriberPipeline = _PrewarmAwarePipeline
        return _PrewarmAwarePipeline

    with (
        patch("src.web_api._load_scriber_pipeline_runtime", side_effect=load_runtime),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.hide_recording_overlay"),
    ):
        start_task = asyncio.create_task(ctl.start_listening())
        assert await asyncio.wait_for(
            asyncio.to_thread(import_started.wait, 1.0),
            timeout=1.5,
        )
        drain_task = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=2.0))
        await asyncio.sleep(0)
        finish_import.set()
        await asyncio.wait_for(drain_task, timeout=2.5)
        await asyncio.gather(start_task, return_exceptions=True)

    assert ctl._shutting_down is True
    assert _PrewarmAwarePipeline.instances == []
    assert manager.stop_reasons == ["live_mic_cold_start_failed"]
    assert ctl._persistent_audio_claim is None
    assert ctl._live_mic_start_task is None
    assert ctl._live_mic_start_in_progress_generation is None
    assert ctl._is_listening is False
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_shutdown_drain_joins_active_live_mic_stop_without_cancelling_it():
    ctl = ScriberWebController(asyncio.get_running_loop())
    session_id = "shutdown-drains-live-stop"
    record = _make_record(session_id)
    stop_entered = asyncio.Event()
    allow_stop = asyncio.Event()

    class _DurableSlowStopPipeline:
        service_name = "openai"

        def __init__(self):
            self.cancelled = False
            self.completed = False

        async def stop(self, *, timeout_secs=None):
            del timeout_secs
            stop_entered.set()
            try:
                await allow_stop.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            self.completed = True

    pipeline = _DurableSlowStopPipeline()
    ctl._current = record
    ctl._session_id = session_id
    ctl._pipeline = pipeline
    ctl._pipeline_task = None
    ctl._active_provider = "openai"
    ctl._is_listening = True

    with (
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_broadcast_history_updated", new=AsyncMock()),
        patch.object(ctl, "_save_transcript_to_db_async", new=AsyncMock()) as save_mock,
        patch.object(ctl, "_resume_idle_mic_prewarm_after_capture"),
        patch.object(ctl, "_show_transcribing_overlay_async"),
        patch.object(ctl, "_hide_recording_overlay_async"),
    ):
        outcome = ctl.request_async_stop_listening()
        background_stop = ctl._background_stop_task
        assert outcome["stopScheduled"] is True
        assert background_stop is not None
        await asyncio.wait_for(stop_entered.wait(), timeout=1.0)

        drain_task = asyncio.create_task(ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0))
        await asyncio.sleep(0)
        assert drain_task.done() is False
        assert background_stop.cancelled() is False

        allow_stop.set()
        pending = await asyncio.wait_for(drain_task, timeout=1.0)
        await asyncio.wait_for(asyncio.shield(background_stop), timeout=1.0)

    assert pending == 0
    assert pipeline.cancelled is False
    assert pipeline.completed is True
    assert background_stop.cancelled() is False
    assert record.status == "completed"
    save_mock.assert_awaited_once_with(record)
    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_shutdown_defers_provider_transport_close_to_active_workflow():
    ctl = ScriberWebController(asyncio.get_running_loop())
    route_ready = asyncio.Event()
    release_route = asyncio.Event()
    session_holder = []

    async def active_provider_route() -> None:
        async with ctl._provider_http_transport.borrow() as route:
            view = await route.session_view(provider="openrouter")
            session_holder.append(view._session)
            route_ready.set()
            await release_route.wait()

    route_task = asyncio.create_task(active_provider_route())
    await asyncio.wait_for(route_ready.wait(), timeout=1.0)
    session = session_holder[0]

    pending = await ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.01)

    assert pending == 1
    assert not session.closed
    assert ctl._provider_http_transport.diagnostics()["closeRequested"] is True
    assert ctl._provider_http_transport.diagnostics()["activeBorrowCount"] == 1

    release_route.set()
    await asyncio.wait_for(route_task, timeout=1.0)
    assert session.closed
    assert ctl._provider_http_transport.diagnostics()["activeBorrowCount"] == 0
    ctl.shutdown()


@pytest.mark.asyncio
async def test_shutdown_drain_reports_a_pending_detached_task():
    ctl = ScriberWebController(asyncio.get_running_loop())
    task_started = asyncio.Event()
    release_task = asyncio.Event()

    async def blocked_work() -> None:
        task_started.set()
        await release_task.wait()

    task = ctl._spawn_detached(blocked_work(), name="shutdown-pending-regression")
    await asyncio.wait_for(task_started.wait(), timeout=1.0)
    try:
        pending = await ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.01)
        assert pending == 1
        assert task.cancelled()
    finally:
        release_task.set()
        await asyncio.gather(task, return_exceptions=True)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_hotkey_dispatch_is_owned_by_the_controller_task_lifecycle(monkeypatch, failed_session_database):
    monkeypatch.setattr("src.web_api_live_mic_control.capture_dictation_target", lambda: None)
    ctl = ScriberWebController(asyncio.get_running_loop())
    task_started = asyncio.Event()
    release_task = asyncio.Event()

    async def blocked_hotkey(_target) -> None:
        task_started.set()
        await release_task.wait()

    ctl._handle_hotkey_toggle = blocked_hotkey  # type: ignore[method-assign]
    ctl._dispatch_hotkey_toggle()
    await asyncio.wait_for(task_started.wait(), timeout=1.0)
    try:
        assert await ctl._wait_for_detached_tasks(timeout_seconds=0.0) == 1
    finally:
        release_task.set()
        hotkey_tasks = [task for task in asyncio.all_tasks() if task.get_name() == "hotkey_toggle"]
        if hotkey_tasks:
            await asyncio.gather(*hotkey_tasks, return_exceptions=True)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_controller_accepts_owned_background_work_from_a_worker_thread():
    ctl = ScriberWebController(asyncio.get_running_loop())
    task_started = asyncio.Event()
    release_task = asyncio.Event()

    async def blocked_work() -> None:
        task_started.set()
        await release_task.wait()

    submitted: list[bool] = []
    thread = threading.Thread(
        target=lambda: submitted.append(
            ctl._spawn_detached_threadsafe(
                blocked_work,
                name="worker-thread-regression",
            )
        ),
    )
    thread.start()
    thread.join(timeout=1.0)
    assert not thread.is_alive()
    try:
        assert submitted == [True]
        # The worker submission is already admitted even though its loop
        # callback cannot run until this test yields.
        assert await ctl._wait_for_detached_tasks(timeout_seconds=0.0) == 1
        await asyncio.wait_for(task_started.wait(), timeout=1.0)
        assert await ctl._wait_for_detached_tasks(timeout_seconds=0.0) == 1
    finally:
        release_task.set()
        await ctl._wait_for_detached_tasks(timeout_seconds=1.0)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancels_analyzer_cleanup_after_the_grace_period(monkeypatch):
    from src.pipeline import _AnalyzerCache

    ctl = ScriberWebController(asyncio.get_running_loop())
    cleanup_started = asyncio.Event()
    cleanup_cancelled = asyncio.Event()

    class BlockingAnalyzer:
        async def cleanup(self) -> None:
            cleanup_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleanup_cancelled.set()
                raise

    monkeypatch.setattr(web_api, "ScriberPipeline", object())
    _AnalyzerCache._cleanup_unclaimed(BlockingAnalyzer(), label="shutdown regression")
    await asyncio.wait_for(cleanup_started.wait(), timeout=1.0)
    try:
        pending = await ctl.drain_background_tasks_for_shutdown(timeout_seconds=0.01)
        assert pending == 1
        assert cleanup_cancelled.is_set()
        assert await _AnalyzerCache.drain_pending_cleanup_tasks(timeout_seconds=0.0) == 0
    finally:
        await _AnalyzerCache.drain_pending_cleanup_tasks(timeout_seconds=1.0, cancel=True)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_plain_live_start_stays_raw_when_post_processing_feature_is_enabled(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_ENABLED", True)
    monkeypatch.setattr(web_api.Config, "SEGMENT_SPEECH_WITH_VAD", False)
    ctl = ScriberWebController(loop)
    _PrewarmAwarePipeline.instances.clear()

    with (
        patch("src.web_api.ScriberPipeline", _PrewarmAwarePipeline),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch.object(ctl, "_emit_workflow_event") as emit_workflow_event,
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await ctl.start_listening()
        pipeline = _PrewarmAwarePipeline.instances[-1]
        assert pipeline.text_injection_enabled is True
        assert ctl._session_id not in ctl._post_processing_session_ids
        start_event = next(
            call
            for call in emit_workflow_event.call_args_list
            if call.kwargs.get("event") == "api.session.start_requested"
        )
        assert start_event.kwargs["meta"]["silero_vad_setting_enabled"] is False

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_dedicated_post_processing_start_marks_session_and_disables_raw_injection(monkeypatch):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(web_api.Config, "POST_PROCESSING_ENABLED", True)
    ctl = ScriberWebController(loop)
    _PrewarmAwarePipeline.instances.clear()

    with (
        patch("src.web_api.ScriberPipeline", _PrewarmAwarePipeline),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "_validate_live_provider_ready", return_value=None),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await ctl.start_listening(post_process=True)
        pipeline = _PrewarmAwarePipeline.instances[-1]
        assert pipeline.text_injection_enabled is False
        assert ctl._session_id in ctl._post_processing_session_ids

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_start_listening_passes_temporary_prewarm_when_always_on_disabled(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setattr(web_api.Config, "DEFAULT_STT_SERVICE", "soniox")
    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 120.0, raising=False)
    monkeypatch.setattr(web_api.Config, "SONIOX_API_KEY", "test-key")
    monkeypatch.setattr(web_api, "RustAudioPrewarmManager", _FakeRustMicPrewarmManager)
    _FakeRustMicPrewarmManager.instances.clear()
    _PrewarmAwarePipeline.instances.clear()

    ctl = ScriberWebController(asyncio.get_running_loop())
    monkeypatch.setattr(ctl, "_validate_live_provider_ready", lambda _provider: None)
    manager = _FakeRustMicPrewarmManager.instances[-1]
    manager.active = True
    manager.temporary = True
    ctl._schedule_post_recording_mic_prewarm_expiry(120.0)

    with (
        patch("src.web_api.ScriberPipeline", _PrewarmAwarePipeline),
        patch.object(ctl, "_select_available_provider", return_value="openai"),
        patch.object(ctl, "broadcast", new=AsyncMock()),
        patch.object(ctl, "_get_overlay", return_value=None),
        patch("src.web_api.show_initializing_overlay"),
        patch("src.web_api.show_recording_overlay"),
    ):
        await ctl.start_listening()

        pipeline = _PrewarmAwarePipeline.instances[-1]

        assert pipeline.mic_prewarm_manager is manager
        assert ctl._mic_post_recording_prewarm_handle is None
        assert manager.pause_calls == 0

        pipeline.stop_gate.set()
        await asyncio.wait_for(ctl._pipeline_task, timeout=1.0)

    await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
    ctl.shutdown()


@pytest.mark.asyncio
async def test_dispatch_hotkey_toggle_debounces_rapid_events(monkeypatch, failed_session_database):
    monkeypatch.setattr("src.web_api_live_mic_control.capture_dictation_target", lambda: None)
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)
    ctl._hotkey_dispatch_debounce_seconds = 0.5

    with (
        patch.object(ctl, "_spawn_detached_threadsafe", return_value=True) as submit,
        patch("src.web_api.time.monotonic", side_effect=[10.0, 10.1, 10.8]),
    ):
        ctl._dispatch_hotkey_toggle()
        ctl._dispatch_hotkey_toggle()
        ctl._dispatch_hotkey_toggle()

    assert submit.call_count == 2


@pytest.mark.asyncio
async def test_toggle_hotkey_poll_loop_triggers_only_on_rising_edge():
    loop = asyncio.get_running_loop()
    ctl = ScriberWebController(loop)

    states = [False, True, True, False, False]
    idx = {"value": 0}

    class _KeyboardStub:
        def is_pressed(self, _hotkey: str) -> bool:
            current = states[idx["value"]]
            if idx["value"] < len(states) - 1:
                idx["value"] += 1
            return current

    ctl._keyboard = _KeyboardStub()

    with patch.object(ctl, "_dispatch_hotkey_toggle") as dispatch_mock:
        task = asyncio.create_task(ctl._toggle_hotkey_poll_loop())
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    dispatch_mock.assert_called_once()


@pytest.mark.asyncio
async def test_live_view_does_not_show_a_final_repeat_the_transcript_dropped():
    ctl = ScriberWebController(asyncio.get_running_loop())
    session_id = "repeat-final-session"
    record = _make_record(session_id)
    ctl._session_id = session_id
    ctl._current = record
    delivered: list[tuple[str, bool]] = []

    async def capture(payload):
        delivered.append((payload["text"], payload["isFinal"]))

    with patch.object(ctl, "broadcast", side_effect=capture):
        ctl._on_transcription("Okay.", True, session_id=session_id)
        ctl._on_transcription("Okay", False, session_id=session_id)
        ctl._on_transcription("Okay.", True, session_id=session_id)
        for _ in range(5):
            await asyncio.sleep(0)
        task = ctl._transcript_broadcast_task
        if task is not None:
            await task

    assert record.content_text() == "Okay."
    # The repeated final still reaches the page so its interim text clears,
    # but carries no text the page would append to the live transcript.
    assert delivered == [("Okay.", True), ("", True)]

    ctl.shutdown()


@pytest.mark.asyncio
async def test_live_mic_audio_conflict_combines_sqlite_reads_and_preserves_precedence(tmp_path):
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "conflict-combined.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_admission_owner_instance = None

    original_to_thread = asyncio.to_thread
    tracked_hops: list[str] = []

    async def counting_to_thread(func, /, *args, **kwargs):
        name = getattr(func, "__name__", "")
        if name in {"_read_live_mic_conflicts", "active"}:
            tracked_hops.append(name)
        return await original_to_thread(func, *args, **kwargs)

    try:
        with (
            patch.object(ctl._meeting_store, "active", return_value=None),
            patch("src.web_api_meeting_helpers.asyncio.to_thread", side_effect=counting_to_thread),
        ):
            assert await web_api._live_mic_audio_conflict(ctl) is None
        assert tracked_hops == ["_read_live_mic_conflicts"]

        foreign = ctl._audio_admission_store.acquire(
            owner_kind="meeting",
            owner_id="meeting-foreign",
            controller_id="other-controller",
        )
        tracked_hops.clear()
        with (
            patch.object(ctl._meeting_store, "active", return_value={"id": "meeting-local"}),
            patch("src.web_api_meeting_helpers.asyncio.to_thread", side_effect=counting_to_thread),
        ):
            info = await web_api._live_mic_audio_conflict(ctl)
        assert info is not None
        assert info.code == "meeting_active"
        assert tracked_hops == ["_read_live_mic_conflicts"]

        tracked_hops.clear()
        with (
            patch.object(ctl._meeting_store, "active", return_value=None),
            patch("src.web_api_meeting_helpers.asyncio.to_thread", side_effect=counting_to_thread),
        ):
            info = await web_api._live_mic_audio_conflict(ctl)
        assert info is not None
        assert info.code == "recording_conflict"
        assert tracked_hops == ["_read_live_mic_conflicts"]

        with patch.object(ctl._meeting_store, "active", return_value=None):
            assert await web_api._live_mic_audio_conflict(ctl, include_foreign_claim=False) is None

        assert ctl._audio_admission_store.release(foreign) is True
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_live_mic_audio_conflict_falls_back_to_patched_helpers(monkeypatch):
    ctl = ScriberWebController(asyncio.get_running_loop())
    foreign_claim = web_api.AudioAdmissionClaim(
        owner_kind="meeting",
        owner_id="meeting-other",
        controller_id="other-controller",
        state_version=1,
        lease_expires_at="2099-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )
    meeting_mock = AsyncMock(return_value=None)
    foreign_mock = AsyncMock(return_value=foreign_claim)
    monkeypatch.setattr(web_api, "_active_meeting_audio_conflict", meeting_mock)
    monkeypatch.setattr(web_api, "_foreign_persistent_audio_claim", foreign_mock)

    try:
        info = await web_api._live_mic_audio_conflict(ctl)
        assert info is not None
        assert info.code == "recording_conflict"
        meeting_mock.assert_awaited_once_with(ctl)
        foreign_mock.assert_awaited_once_with(ctl)
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_warm_live_mic_start_skips_second_conflict_read_when_idle_prewarm_inactive(
    monkeypatch,
    tmp_path,
):
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "warm-start-hops.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_admission_owner_instance = None
    manager = _FakeMicPrewarmManager()
    manager.active = False
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(web_api, "ScriberPipeline", _PrewarmAwarePipeline)

    sqlite_hops: list[str] = []
    original_to_thread = asyncio.to_thread

    async def track_admission_hop(func, /, *args, **kwargs):
        name = getattr(func, "__name__", "")
        if name in {"_read_live_mic_conflicts", "active", "acquire"}:
            sqlite_hops.append(name)
        return await original_to_thread(func, *args, **kwargs)

    conflict_calls: list[dict] = []
    original_conflict = web_api._live_mic_audio_conflict

    async def spy_conflict(controller, *, include_foreign_claim=True):
        conflict_calls.append({"include_foreign_claim": include_foreign_claim})
        return await original_conflict(controller, include_foreign_claim=include_foreign_claim)

    try:
        with (
            patch("src.web_api._live_mic_audio_conflict", side_effect=spy_conflict),
            patch("src.web_api_meeting_helpers.asyncio.to_thread", side_effect=track_admission_hop),
            patch.object(ctl._meeting_store, "active", return_value=None),
            patch.object(ctl, "_select_available_provider", return_value="openai"),
            patch.object(ctl, "_validate_live_provider_ready", return_value=None),
            patch.object(ctl, "broadcast", new=AsyncMock()),
            patch.object(ctl, "_get_overlay", return_value=None),
            patch("src.web_api.show_initializing_overlay"),
            patch("src.web_api.hide_recording_overlay"),
        ):
            result = await ctl.start_listening()
            assert result is None
            assert conflict_calls == [{"include_foreign_claim": True}]
            assert sqlite_hops == ["_read_live_mic_conflicts", "acquire"]
            assert manager.pause_calls == 1
            await ctl.stop_listening()
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
        ctl.shutdown()


@pytest.mark.asyncio
async def test_warm_live_mic_start_rechecks_without_foreign_claim_when_active_prewarm_paused(
    monkeypatch,
    tmp_path,
):
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._audio_admission_store = web_api.AudioAdmissionStore(tmp_path / "warm-start-recheck.db")
    ctl._audio_admission_store.initialize()
    ctl._audio_admission_owner_instance = None
    manager = _FakeMicPrewarmManager()
    manager.active = False
    ctl._mic_prewarm = manager
    _PrewarmAwarePipeline.instances.clear()

    monkeypatch.setattr(web_api.Config, "MIC_ALWAYS_ON", False, raising=False)
    monkeypatch.setattr(web_api.Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(web_api, "ScriberPipeline", _PrewarmAwarePipeline)

    conflict_calls: list[dict] = []
    original_conflict = web_api._live_mic_audio_conflict

    async def spy_conflict(controller, *, include_foreign_claim=True):
        conflict_calls.append({"include_foreign_claim": include_foreign_claim})
        return await original_conflict(controller, include_foreign_claim=include_foreign_claim)

    try:
        with (
            patch("src.web_api._live_mic_audio_conflict", side_effect=spy_conflict),
            patch.object(ctl, "_pause_idle_mic_prewarm_for_capture", new=AsyncMock(return_value=True)),
            patch.object(ctl._meeting_store, "active", return_value=None),
            patch.object(ctl, "_select_available_provider", return_value="openai"),
            patch.object(ctl, "_validate_live_provider_ready", return_value=None),
            patch.object(ctl, "broadcast", new=AsyncMock()),
            patch.object(ctl, "_get_overlay", return_value=None),
            patch("src.web_api.show_initializing_overlay"),
            patch("src.web_api.hide_recording_overlay"),
        ):
            result = await ctl.start_listening()
            assert result is None
            assert conflict_calls == [
                {"include_foreign_claim": True},
                {"include_foreign_claim": False},
            ]
            await ctl.stop_listening()
    finally:
        await ctl.drain_background_tasks_for_shutdown(timeout_seconds=1.0)
        ctl.shutdown()
