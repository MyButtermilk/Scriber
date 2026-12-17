"""Device and autostart routes exercised without web_api.create_app."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.api.device_routes import DeviceControllerPort, register_device_routes


class _StubController:
    def __init__(self) -> None:
        self.refresh_hints: list[dict | None] = []

    def microphones_snapshot(self) -> dict[str, Any]:
        return {
            "devices": [{"id": "mic-1", "name": "Headset"}],
            "resolvedMicDevice": "mic-1",
            "resolvedFavoriteMic": "",
            "favoriteMicAvailable": False,
        }

    def request_microphone_refresh(self, hint_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        self.refresh_hints.append(hint_payload)
        return {"scheduled": True}


async def _client(controller: _StubController) -> TestClient:
    app = web.Application()
    register_device_routes(app, controller=controller)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_autostart_is_reported_unavailable_and_rejects_mutation():
    client = await _client(_StubController())
    try:
        read = await client.get("/api/autostart")
        assert read.status == 200
        assert await read.json() == {
            "enabled": False,
            "available": False,
            "message": "Desktop autostart is managed by the Tauri shell",
        }

        write = await client.post("/api/autostart")
        assert write.status == 409
        assert (await write.json())["available"] is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_microphones_are_listed_from_the_controller():
    client = await _client(_StubController())
    try:
        payload = await (await client.get("/api/microphones")).json()
        assert payload == {
            "devices": [{"id": "mic-1", "name": "Headset"}],
            "resolvedMicDevice": "mic-1",
            "resolvedFavoriteMic": "",
            "favoriteMicAvailable": False,
        }
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_refresh_accepts_an_empty_body_as_no_hint():
    controller = _StubController()
    client = await _client(controller)
    try:
        response = await client.post("/api/microphones/refresh")
        assert response.status == 200
        assert (await response.json())["scheduled"] is True
    finally:
        await client.close()
    assert controller.refresh_hints == [None]


@pytest.mark.asyncio
async def test_refresh_passes_a_hint_through_and_rejects_malformed_bodies():
    controller = _StubController()
    client = await _client(controller)
    try:
        assert (await client.post("/api/microphones/refresh", json={"reason": "device_change"})).status == 200

        invalid = await client.post("/api/microphones/refresh", data="not json")
        assert invalid.status == 400
        assert (await invalid.json())["message"] == "Invalid JSON"

        not_object = await client.post("/api/microphones/refresh", json=["nope"])
        assert not_object.status == 400
        assert (await not_object.json())["message"] == "Expected JSON object"
    finally:
        await client.close()
    assert controller.refresh_hints == [{"reason": "device_change"}]


def test_controller_adapter_matches_the_device_port(assert_protocol_contract):
    from src.web_api import ScriberWebController

    assert_protocol_contract(
        DeviceControllerPort,
        ScriberWebController,
        methods={"microphones_snapshot", "request_microphone_refresh"},
    )
