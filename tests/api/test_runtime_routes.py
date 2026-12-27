"""Runtime routes exercised without web_api.create_app.

The point of the extraction is that this domain now stands on its own: a bare
aiohttp application plus a stub controller is enough. None of these tests
construct a ScriberWebController, a pipeline, or an audio device.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.http_security import attachment_content_disposition
from src.api.runtime_routes import APP_SHUTDOWN_EVENT, RuntimeControllerPort, register_runtime_routes
from src.core.rest_contracts import REST_API_VERSION
from src.runtime.update_admission import update_admission_for


class _StubController:
    def __init__(self) -> None:
        self.broadcasts: list[dict] = []
        self.flush_result: dict | None = {
            "sourceInstanceId": "instance-a",
            "heartbeatSequence": 7,
        }

    def get_health(self) -> dict:
        return {"ok": True}

    def get_state(self) -> dict:
        return {"state": "idle"}

    async def get_update_readiness(self) -> dict:
        return {"idle": False, "revision": None}

    def get_runtime_info(self) -> dict:
        return {"runtimeMode": "python-web"}

    def get_post_processing_diagnostics(self, *, limit: int) -> dict:
        return {"limit": limit}

    def get_audio_diagnostics(self) -> dict:
        return {"microphone": {}}

    def get_hot_path_metrics(self, *, limit: int, include_active: bool) -> dict:
        return {"limit": limit, "includeActive": include_active}

    def request_frontend_performance_flush(self, source_instance_id: str) -> dict | None:
        assert source_instance_id == "instance-a"
        return self.flush_result

    async def broadcast(self, event: dict) -> None:
        self.broadcasts.append(event)


def test_controller_adapter_matches_the_runtime_port(assert_protocol_contract):
    from src.web_api import ScriberWebController

    assert_protocol_contract(
        RuntimeControllerPort,
        ScriberWebController,
        methods={
            "broadcast",
            "get_health",
            "get_state",
            "get_update_readiness",
            "get_runtime_info",
            "get_frontend_ready",
            "record_frontend_ready",
            "get_frontend_performance",
            "record_frontend_performance",
            "request_frontend_performance_flush",
            "get_audio_diagnostics",
            "get_post_processing_diagnostics",
            "get_hot_path_metrics",
        },
    )


async def _client(
    controller: _StubController,
    *,
    shutdown_event: asyncio.Event | None = None,
) -> TestClient:
    app = web.Application()
    register_runtime_routes(app, controller=controller)
    if shutdown_event is not None:
        app[APP_SHUTDOWN_EVENT] = shutdown_event
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_health_and_state_read_through_to_the_controller():
    controller = _StubController()
    client = await _client(controller)
    try:
        health = await client.get("/api/health")
        state = await client.get("/api/state")
        assert await health.json() == {"ok": True}
        assert await state.json() == {"state": "idle"}
        readiness = await client.get("/api/runtime/update-readiness")
        assert readiness.headers["Cache-Control"] == "no-store"
        assert await readiness.json() == {"apiVersion": REST_API_VERSION, "idle": False, "revision": None}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_diagnostics_limits_fall_back_to_defaults_on_junk_input():
    controller = _StubController()
    client = await _client(controller)
    try:
        parsed = await client.get("/api/runtime/post-processing-diagnostics?limit=5")
        junk = await client.get("/api/runtime/post-processing-diagnostics?limit=abc")
        assert await parsed.json() == {"limit": 5}
        assert await junk.json() == {"limit": 20}

        metrics = await client.get("/api/metrics/hot-path?limit=3&includeActive=yes")
        assert await metrics.json() == {"limit": 3, "includeActive": True}
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_frontend_performance_rejects_out_of_range_and_unbounded_query():
    controller = _StubController()
    client = await _client(controller)
    try:
        negative = await client.get("/api/runtime/frontend-performance?afterSequence=-1")
        assert negative.status == 400

        unparsable = await client.get("/api/runtime/frontend-performance?afterSequence=x")
        assert unparsable.status == 400

        oversized = await client.get("/api/runtime/frontend-performance?sourceInstanceId=" + "a" * 65)
        assert oversized.status == 400
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_flush_request_broadcasts_and_reports_a_changed_source():
    controller = _StubController()
    client = await _client(controller)
    try:
        accepted = await client.post(
            "/api/runtime/frontend-performance/flush-request",
            json={"apiVersion": REST_API_VERSION, "sourceInstanceId": "instance-a"},
        )
        assert accepted.status == 202
        assert len(controller.broadcasts) == 1

        controller.flush_result = None
        conflict = await client.post(
            "/api/runtime/frontend-performance/flush-request",
            json={"apiVersion": REST_API_VERSION, "sourceInstanceId": "instance-a"},
        )
        assert conflict.status == 409
        assert len(controller.broadcasts) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_post_endpoints_reject_a_non_object_body():
    controller = _StubController()
    client = await _client(controller)
    try:
        response = await client.post("/api/runtime/frontend-ready", json=["not", "an", "object"])
        assert response.status == 400
        assert (await response.json())["message"] == "Expected JSON object"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_shutdown_requires_a_configured_session_token(monkeypatch):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    controller = _StubController()
    client = await _client(controller)
    try:
        unconfigured = await client.post("/api/runtime/shutdown")
        assert unconfigured.status == 403

        monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "a-secret")
        unauthenticated = await client.post("/api/runtime/shutdown")
        assert unauthenticated.status == 401

        # run_server publishes the event after create_app returns, so a
        # request that arrives before that must not claim success.
        missing_event = await client.post(
            "/api/runtime/shutdown",
            headers={"X-Scriber-Token": "a-secret"},
        )
        assert missing_event.status == 503
    finally:
        await client.close()

    stop_event = asyncio.Event()
    client = await _client(controller, shutdown_event=stop_event)
    try:
        accepted = await client.post(
            "/api/runtime/shutdown",
            headers={"X-Scriber-Token": "a-secret"},
        )
        assert accepted.status == 200
        assert stop_event.is_set()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_conditional_update_requires_the_managed_header_and_exact_idle_revision(monkeypatch):
    stop = asyncio.Event()
    controller = _StubController()
    path = "/api/runtime/update-reservation"
    revision = "a" * 64
    headers = {"X-Scriber-Token": "fixture"}
    body = {"apiVersion": REST_API_VERSION, "revision": revision}
    client = await _client(controller, shutdown_event=stop)
    try:
        monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
        assert (await client.post(path, headers=headers, json=body)).status == 403
        monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "fixture")
        for credentials in ({}, {"Authorization": "Bearer fixture"}, {"X-Scriber-Token": "wrong"}):
            assert (await client.post(path, headers=credentials, json=body)).status == 401
        assert (await client.post(path + "?scriberToken=fixture", json=body)).status == 401
        origin = {**headers, "Origin": "http://tauri.localhost"}
        assert (await client.post(path, headers=origin, json=body)).status == 403
        for invalid in ([], {}, {**body, "apiVersion": "2"}, {**body, "revision": "x" * 64}):
            assert (await client.post(path, headers=headers, json=invalid)).status == 400
        # An active controller, a changed revision, or storage timeouts must
        # all leave the same live backend open to real work and a later retry.
        assert (await client.post(path, headers=headers, json=body)).status == 409
        controller.get_update_readiness = AsyncMock(return_value={"idle": True, "revision": "b" * 64})
        assert (await client.post(path, headers=headers, json=body)).status == 409
        controller.get_update_readiness = AsyncMock(side_effect=TimeoutError)
        assert (await client.post(path, headers=headers, json=body)).status == 503
        assert not stop.is_set()
        async with update_admission_for(controller).activity() as admitted:
            assert admitted
        controller.get_update_readiness = AsyncMock(return_value={"idle": True, "revision": revision})
        result = await client.post(path, headers=headers, json=body)
        assert result.status == 200 and result.headers["Cache-Control"] == "no-store"
        assert await result.json() == {**body, "reserved": True}
        assert stop.is_set()
        assert (await client.post(path, headers=headers, json=body)).status == 409
        assert (await client.post("/api/runtime/shutdown", headers=headers)).status == 200
        assert not (await (await client.get("/api/runtime/update-readiness")).json())["idle"]
        async with update_admission_for(controller).activity() as admitted:
            assert not admitted
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_update_compare_rejects_work_finishing_during_storage_read_and_admits_only_one_owner(monkeypatch):
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "fixture")
    stop = asyncio.Event()
    reading, resume = asyncio.Event(), asyncio.Event()
    controller = _StubController()
    path = "/api/runtime/update-reservation"
    revision = "a" * 64
    headers = {"X-Scriber-Token": "fixture"}
    body = {"apiVersion": REST_API_VERSION, "revision": revision}

    async def delayed_snapshot():
        reading.set()
        await resume.wait()
        return {"idle": True, "revision": revision}

    controller.get_update_readiness = delayed_snapshot
    app = web.Application()
    register_runtime_routes(app, controller=controller)
    app[APP_SHUTDOWN_EVENT] = stop
    accepted = []

    async def control(request):
        accepted.append(request.path)
        return web.json_response({"ok": True})

    actions = ["/api/live-mic/toggle", "/api/live-mic/stop", "/api/meetings", "/api/file/transcribe"]
    for action in actions:
        app.router.add_post(action, control)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        async with asyncio.timeout(5):
            pending = asyncio.create_task(client.post(path, headers=headers, json=body))
            await reading.wait()
            for action in actions:
                assert (await client.post(action)).status == 200
            resume.set()
            assert (await pending).status == 409 and not stop.is_set()
            assert accepted == actions
            first, second = await asyncio.gather(*(client.post(path, headers=headers, json=body) for _ in range(2)))
            assert sorted([first.status, second.status]) == [200, 409]
            assert stop.is_set()
            for action in actions:
                assert (await client.post(action)).status == 409
            assert accepted == actions
    finally:
        resume.set()
        await client.close()


@pytest.mark.asyncio
async def test_runtime_logs_report_a_collector_failure_as_500(monkeypatch):
    def explode(**_kwargs):
        raise OSError("log directory unreadable")

    monkeypatch.setattr("src.api.runtime_routes.collect_debug_logs", explode)
    controller = _StubController()
    client = await _client(controller)
    try:
        response = await client.get("/api/runtime/logs")
        assert response.status == 500
        assert (await response.json())["message"] == "Failed to collect runtime logs"
    finally:
        await client.close()


@pytest.mark.parametrize(
    "filename",
    [
        'scriber "support".zip',
        "scriber\\support.zip",
        "scriber/support.zip",
        "scriber\r\nX-Injected: 1.zip",
    ],
)
def test_attachment_header_never_carries_a_quote_or_separator(filename):
    """Checked on the builder, not through a file.

    Windows rejects these characters in a path outright, so a bundle named
    this way cannot be created on the platform Scriber ships on. The header
    still has to survive them, because the name reaches it as a string.
    """
    disposition = attachment_content_disposition(filename)
    quoted = disposition.split("filename=", 1)[1].split(";", 1)[0]
    assert quoted.startswith('"') and quoted.endswith('"')
    assert '"' not in quoted[1:-1]
    assert "\r" not in disposition and "\n" not in disposition


@pytest.mark.asyncio
async def test_support_bundle_encodes_a_non_ascii_filename(monkeypatch, tmp_path):
    bundle = tmp_path / "Scriber Diagnose Überblick.zip"
    bundle.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    monkeypatch.setattr(
        "src.api.runtime_routes.create_support_bundle",
        lambda **_kwargs: bundle,
    )
    controller = _StubController()
    client = await _client(controller)
    try:
        response = await client.post("/api/runtime/support-bundle")
        assert response.status == 200
        disposition = response.headers["Content-Disposition"]
        # The ASCII fallback stays readable; the exact name rides in filename*.
        assert 'filename="Scriber Diagnose _berblick.zip"' in disposition
        assert "filename*=UTF-8''Scriber%20Diagnose%20%C3%9Cberblick.zip" in disposition
    finally:
        await client.close()
