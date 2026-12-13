"""Settings routes exercised without web_api.create_app."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.settings_routes import SettingsControllerPort, register_settings_routes


class _StubController:
    def __init__(self) -> None:
        self.received: list[dict] = []
        self.update_error: Exception | None = None

    async def settings_snapshot(self) -> dict[str, Any]:
        return {"language": "de"}

    async def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.update_error is not None:
            raise self.update_error
        self.received.append(payload)
        return {"language": payload.get("language", "de")}


async def _client(controller: _StubController) -> TestClient:
    app = web.Application()
    register_settings_routes(app, controller=controller)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_get_returns_the_controller_snapshot():
    client = await _client(_StubController())
    try:
        response = await client.get("/api/settings")
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {"language": "de"}
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", ["before_engine_change", "before_key_change"])
async def test_reconciliation_get_waits_for_the_entire_cloud_switch(monkeypatch, tmp_path, pause):
    """The client has no PUT acknowledgement when it requests the runtime settings again."""
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_POST_PROCESSING_ENGINE", "local")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    from src import config, web_api
    from src.runtime import diagnostic_preferences

    monkeypatch.setattr(config, "_json_settings", {})
    monkeypatch.setattr(config.Config, "POST_PROCESSING_ENGINE", "local")
    monkeypatch.setattr(config.Config, "OPENROUTER_API_KEY", "")
    loop = asyncio.get_running_loop()
    paused = asyncio.Event()
    release = threading.Event()
    read_attempted = asyncio.Event()
    snapshots = []

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                read_attempted.set()
            return await super().acquire()

    def pause_update(*_args):
        loop.call_soon_threadsafe(paused.set)
        assert release.wait(5)

    async def unload():
        if pause == "before_engine_change":
            await asyncio.to_thread(pause_update)

    def snapshot():
        assert threading.current_thread() is not threading.main_thread()
        snapshots.append(config.Config.POST_PROCESSING_ENGINE)
        loop.call_soon_threadsafe(read_attempted.set)
        return {
            "postProcessingEngine": config.Config.POST_PROCESSING_ENGINE,
            "apiKeys": {"openrouter": config.Config.OPENROUTER_API_KEY},
        }

    # Exercise the production update and its actual suspension points without
    # constructing device, provider, database or settings persistence services.
    controller = object.__new__(web_api.ScriberWebController)
    controller._settings_update_lock = ObservedLock()
    controller._local_polisher = SimpleNamespace(unload=unload)
    controller._local_polishing_prewarm_tasks = {}
    controller._local_polishing_model_snapshot = Mock(return_value=None)
    controller._schedule_settings_persist = Mock()
    controller.broadcast = AsyncMock()
    controller.get_settings = snapshot
    payload = {"postProcessingEngine": "cloud", "apiKeys": {"openrouter": " synthetic "}}
    if pause == "before_key_change":
        monkeypatch.setattr(diagnostic_preferences, "apply_diagnostic_logging_preference", pause_update)
        payload["diagnosticLoggingEnabled"] = False

    app = web.Application()
    register_settings_routes(app, controller=controller)
    async with TestClient(TestServer(app)) as client, asyncio.timeout(10):
        write = asyncio.create_task(client.put("/api/settings", json=payload))
        try:
            await paused.wait()
            expected_engine = "local" if pause == "before_engine_change" else "cloud"
            assert expected_engine == config.Config.POST_PROCESSING_ENGINE
            assert config.Config.OPENROUTER_API_KEY == ""
            read = asyncio.create_task(client.get("/api/settings"))
            await read_attempted.wait()
            assert snapshots == []
        finally:
            release.set()
            response = await write
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        # Ignore the PUT result and reconcile only from the GET.
        response.release()
        assert await (await read).json() == {"postProcessingEngine": "cloud", "apiKeys": {"openrouter": "synthetic"}}
        assert snapshots == ["cloud", "cloud"]
        controller._schedule_settings_persist.assert_called_once_with()


@pytest.mark.asyncio
async def test_cancelled_reconciliation_does_not_release_the_writers_lock():
    from src.web_api import ScriberWebController

    controller = object.__new__(ScriberWebController)
    controller._settings_update_lock = asyncio.Lock()
    controller.get_settings = Mock(return_value={"postProcessingEngine": "cloud"})
    async with controller._settings_update_lock:
        waiting = asyncio.create_task(controller.settings_snapshot())
        await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert controller._settings_update_lock.locked()
        controller.get_settings.assert_not_called()
    assert await asyncio.wait_for(controller.settings_snapshot(), timeout=5) == {"postProcessingEngine": "cloud"}


@pytest.mark.asyncio
async def test_put_rejects_a_body_that_is_not_json():
    client = await _client(_StubController())
    try:
        response = await client.put("/api/settings", data="not json")
        assert response.status == 400
        assert (await response.json())["message"] == "Invalid JSON"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_put_normalises_a_non_object_body_to_an_empty_update():
    controller = _StubController()
    client = await _client(controller)
    try:
        assert (await client.put("/api/settings", json=["nope"])).status == 200
    finally:
        await client.close()
    assert controller.received == [{}]


@pytest.mark.asyncio
async def test_put_reports_a_rejected_value_as_400_and_a_failure_as_500():
    controller = _StubController()
    client = await _client(controller)
    try:
        controller.update_error = ValueError("hotkey is already in use")
        rejected = await client.put("/api/settings", json={"hotkey": "ctrl+d"})
        assert rejected.status == 400
        assert (await rejected.json())["message"] == "hotkey is already in use"

        controller.update_error = RuntimeError("disk full")
        failed = await client.put("/api/settings", json={})
        assert failed.status == 500
        assert (await failed.json())["message"] == "disk full"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_put_falls_back_to_a_generic_message_for_an_empty_failure():
    controller = _StubController()
    controller.update_error = RuntimeError("")
    client = await _client(controller)
    try:
        response = await client.put("/api/settings", json={})
        assert response.status == 500
        assert (await response.json())["message"] == "Failed to update settings"
    finally:
        await client.close()


def test_controller_adapter_matches_the_settings_port(assert_protocol_contract):
    from src.web_api import ScriberWebController

    assert_protocol_contract(
        SettingsControllerPort,
        ScriberWebController,
        methods={"settings_snapshot", "update_settings"},
    )
