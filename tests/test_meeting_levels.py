"""Real recorder callback and event delivery, with a deterministic 10 ms source clock."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import web

from src import web_api, web_api_meeting_levels
from src.core.ws_contracts import meeting_audio_level_event, status_event
from src.web_api_meeting_levels import MeetingLevels


def _controller():
    controller = object.__new__(web_api.ScriberWebController)
    controller._clients = {}
    controller._client_send_locks = {}
    controller._validate_ws_contracts = True
    controller._shutting_down = False
    controller._pending_control_payloads = {}
    controller._control_broadcast_task = None
    controller._refresh_client_snapshots()
    return controller


@pytest.mark.parametrize(
    ("mode", "events", "calculations"),
    [(None, 0, 0), ("off", 0, 0), ("presence", 20, 20), ("meter", 200, 500), ("legacy", 500, 500)],
)
def test_meeting_visibility_only_throttles_meters(monkeypatch, mode, events, calculations):
    controller = _controller()
    if mode is not None:
        controller._meeting_levels = MeetingLevels({web.WebSocketResponse(): mode})
    rms = Mock(wraps=web_api_meeting_levels.pcm16le_rms)
    monkeypatch.setattr(web_api_meeting_levels, "pcm16le_rms", rms)
    monkeypatch.setattr(web_api_meeting_levels, "monotonic_ns", lambda: tick * 10_000_000)
    jobs = []
    controller._loop = SimpleNamespace(call_soon_threadsafe=lambda _fn, value: jobs.append(value))
    received = {"microphone": [], "system": []}
    transcriber = SimpleNamespace(enqueue_from_thread=lambda source, value: received[source].append(value))
    silence = bytes(320)
    peak = (16_384).to_bytes(2, "little") * 160
    for tick in range(1000):
        controller.on_meeting_pcm("m", transcriber, "microphone", peak)
        controller.on_meeting_pcm("m", transcriber, "mic_clean", peak if tick == 4 else silence)
        controller.on_meeting_pcm("m", transcriber, "system", silence)

    assert received["microphone"] == [silence] * 4 + [peak] + [silence] * 995
    assert received["system"] == [silence] * 1000
    assert rms.call_count == calculations
    assert len(jobs) == events
    assert [job["source"] for job in jobs] == ["microphone", "system"] * (events // 2)
    if mode == "meter":
        # A brief peak between two UI paints is visible exactly once.
        assert [job["rms"] for job in jobs if job["rms"]] == [0.5]
        assert jobs[2]["rms"] == 0.5


@pytest.mark.asyncio
async def test_only_subscribed_views_receive_levels_and_all_still_receive_state(monkeypatch):
    controller = _controller()
    meter, pill, overlay, legacy = (web.WebSocketResponse() for _ in range(4))
    delivered = {ws: [] for ws in (meter, pill, overlay, legacy)}
    for ws in delivered:
        await controller.add_client(ws)
    controller.set_meeting_level_mode(meter, "meter")
    controller.set_meeting_level_mode(pill, "presence")
    controller.set_meeting_level_mode(overlay, "off")
    controller.set_meeting_level_mode(overlay, "invalid")
    monkeypatch.setattr(web_api_meeting_levels, "monotonic_ns", lambda: _tick * 100_000_000)

    async def send(ws, message):
        delivered[ws].append(json.loads(message)["type"])
        return True

    controller.send_client_text = send
    for _tick in range(20):
        for source in ("microphone", "system"):
            await controller.broadcast(meeting_audio_level_event("m", source, 0.0))
    assert [len(delivered[ws]) for ws in (meter, pill, overlay, legacy)] == [40, 4, 0, 40]
    await controller.broadcast(status_event("Ready", False))
    assert all(items[-1] == "status" for items in delivered.values())

    for ws in (meter, pill, legacy):
        await controller.remove_client(ws)
    controller.set_meeting_level_mode(legacy, "meter")
    assert controller._meeting_levels.sample("m", "microphone", bytes(320)) is None
    assert controller._client_count == 1
    controller.set_meeting_level_mode(overlay, "meter")
    assert controller._meeting_levels.sample("m", "microphone", bytes(320)) == 0.0
    controller.set_meeting_level_mode(overlay, "off")
    controller.set_meeting_level_mode(overlay, "meter")
    assert controller._meeting_levels.sample("m", "microphone", bytes(320)) == 0.0

    async def failed(_ws, _message):
        return False

    controller.send_client_text = failed
    await controller.broadcast(meeting_audio_level_event("m", "microphone", 0.25))
    assert controller._client_count == 0
    assert not controller._client_send_locks
    assert not controller._meeting_levels.clients("m", "microphone")


@pytest.mark.asyncio
async def test_pending_websocket_send_keeps_latest_level_for_each_track():
    controller = _controller()
    controller._loop = asyncio.get_running_loop()
    seen = []
    blocked = asyncio.Event()
    release = asyncio.Event()

    async def deliver(payload):
        seen.append((payload["source"], payload["rms"]))
        blocked.set()
        await release.wait()

    controller.broadcast = deliver
    controller._enqueue_control_broadcast(meeting_audio_level_event("m", "system", 0.1))
    await asyncio.wait_for(blocked.wait(), 5.0)
    for value in (0.25, 0.5):
        for source in ("microphone", "system"):
            controller._enqueue_control_broadcast(meeting_audio_level_event("m", source, value))
    assert len(controller._pending_control_payloads) == 2
    release.set()
    await asyncio.wait_for(controller._control_broadcast_task, 5.0)
    assert seen == [("system", 0.1), ("microphone", 0.5), ("system", 0.5)]
