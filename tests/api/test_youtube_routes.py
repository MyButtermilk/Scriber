"""YouTube routes exercised without web_api.create_app."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientError, web
from aiohttp.test_utils import TestClient, TestServer

from src import youtube_api, youtube_login
from src.api import operation_diagnostics, youtube_routes
from src.api.app_keys import APP_HTTP_SESSION
from src.api.youtube_routes import (
    PublicRecordPort,
    YoutubeControllerPort,
    register_youtube_routes,
    safe_thumbnail_url,
)
from src.youtube_session import YouTubeSession


class _StubController:
    def __init__(self) -> None:
        self.started: list[dict] = []
        self.error: Exception | None = None
        self.admission_pending = False

    async def start_youtube_transcription(self, payload: dict) -> Any:
        if self.error is not None:
            raise self.error
        self.started.append(payload)

        class _Record:
            admission_pending = self.admission_pending

            def to_submission(self) -> dict:
                return {"id": "rec-1", **({"admissionPending": True} if self.admission_pending else {})}

        return _Record()


async def _client(controller: _StubController, *, session: object | None = None) -> TestClient:
    app = web.Application()
    register_youtube_routes(app, controller=controller)
    if session is not None:
        app[APP_HTTP_SESSION] = session
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_explicit_session_import_status_and_clear_never_return_credentials(monkeypatch):
    session = YouTubeSession()
    monkeypatch.setattr(youtube_routes, "youtube_session", session)
    client = await _client(_StubController())
    try:
        initial = await client.get("/api/youtube/session")
        assert await initial.json() == {"connected": False}
        content = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tprivate-value"
        imported = await client.post("/api/youtube/session", json={"cookies": content})
        assert imported.status == 200
        assert await imported.json() == {"connected": True}
        assert imported.headers["Cache-Control"] == "no-store"
        invalid = await client.post("/api/youtube/session", json={"cookies": "secret-invalid"})
        assert invalid.status == 400
        assert "secret-invalid" not in await invalid.text()
        assert session.status() == {"connected": True}
        oversized = await client.post("/api/youtube/session", data=b"x" * (128 * 1024 + 1))
        assert oversized.status == 400
        cleared = await client.delete("/api/youtube/session")
        assert await cleared.json() == {"connected": False}
        assert session.snapshot() == ()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_addon_free_login_routes_start_poll_cancel_and_cleanup(monkeypatch):
    session = YouTubeSession()
    monkeypatch.setattr(youtube_routes, "youtube_session", session)
    monkeypatch.setattr(youtube_login, "find_login_browser", lambda: Path("fixture-chrome.exe"))
    entered, cleaned = asyncio.Event(), asyncio.Event()

    async def collect(browser, ready):
        ready()
        entered.set()
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    monkeypatch.setattr(youtube_login, "_collect_session", collect)
    client = await _client(_StubController())
    try:
        assert (await (await client.get("/api/youtube/session/login")).json())["state"] == "idle"
        assert not entered.is_set()
        started = await client.post("/api/youtube/session/login")
        assert started.headers["Cache-Control"] == "no-store"
        assert (await started.json())["state"] == "opening"
        await entered.wait()
        assert (await (await client.get("/api/youtube/session/login")).json())["state"] == "waiting"
        assert (await (await client.delete("/api/youtube/session/login")).json())["state"] == "idle"
        assert cleaned.is_set()
        assert session.snapshot() == ()
        entered.clear()
        cleaned.clear()
        await client.post("/api/youtube/session/login")
        await entered.wait()
    finally:
        await client.close()
    assert cleaned.is_set()


@pytest.mark.asyncio
async def test_thumbnail_allowlist_accepts_youtube_cdn_and_rejects_other_urls():
    for url in (
        "https://i.ytimg.com/vi/abc123/hqdefault.jpg",
        "https://img.youtube.com/vi/abc123/mqdefault.jpg",
        "https://yt3.ggpht.com/abc123=s88-c-k-c0x00ffffff-no-rj",
        "https://yt3.googleusercontent.com/ytc/abc123=s88",
    ):
        assert safe_thumbnail_url(url) == url

    for url in (
        "http://i.ytimg.com/vi/abc123/hqdefault.jpg",
        "https://evil.example/vi/abc123/hqdefault.jpg",
        "https://lh3.googleusercontent.com/private=s88",
        "https://yt3.ggpht.com.evil.example/abc123",
        "https://user:pass@i.ytimg.com/vi/abc.jpg",
        "https://i.ytimg.com:8443/vi/abc.jpg",
        "",
    ):
        assert safe_thumbnail_url(url) is None

    client = await _client(_StubController())
    try:
        response = await client.get(
            "/api/youtube/thumbnail",
            params={"url": "https://evil.example/vi/abc.jpg"},
        )
        assert response.status == 400
        assert (await response.json())["message"] == "Invalid YouTube thumbnail URL"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_read_limited_response_body_stops_at_the_cap():
    class _Content:
        def __init__(self) -> None:
            self.remaining = 5000

        async def read(self, size: int) -> bytes:
            chunk = min(size, self.remaining)
            self.remaining -= chunk
            return b"x" * chunk

    assert len(await youtube_routes.read_limited_response_body(_Content(), 8000)) == 5000

    with pytest.raises(ValueError):
        await youtube_routes.read_limited_response_body(_Content(), 100)


@pytest.mark.asyncio
async def test_search_and_video_validate_inputs_and_api_key_before_network(monkeypatch):
    client = await _client(_StubController())
    try:
        monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "   ", raising=False)
        no_key = await client.get("/api/youtube/search", params={"q": "cats"})
        assert no_key.status == 400 and "YOUTUBE_API_KEY" in (await no_key.json())["message"]

        monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "test-key", raising=False)
        assert (await client.get("/api/youtube/search")).status == 400
        assert (await client.get("/api/youtube/search", params={"q": "x" * 501})).status == 400

        no_session = await client.get("/api/youtube/search", params={"q": "cats"})
        assert no_session.status == 500 and (await no_session.json())["message"] == "HTTP session not initialized"

        missing_id = await client.get("/api/youtube/video")
        assert missing_id.status == 400
        assert (await missing_id.json())["message"] == "Missing video ID or URL parameter"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_search_routes_a_direct_video_url_around_the_search_api(monkeypatch):
    monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "test-key", raising=False)
    seen: dict[str, str] = {}

    async def fake_get_video_by_id(api_key, video_id, *, session, timeout=None):
        seen["videoId"] = video_id
        return {"videoId": video_id}

    async def fail_search(*_args, **_kwargs):
        raise AssertionError("a direct video URL must not reach the search API")

    monkeypatch.setattr(youtube_routes, "get_video_by_id", fake_get_video_by_id)
    monkeypatch.setattr(youtube_routes, "search_youtube_videos", fail_search)

    client = await _client(_StubController(), session=object())
    try:
        response = await client.get(
            "/api/youtube/search",
            params={"q": "https://www.youtube.com/live/-Ppvp4uM7Kw?si=abc"},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 200
    assert seen == {"videoId": "-Ppvp4uM7Kw"}
    assert payload["items"][0]["videoId"] == "-Ppvp4uM7Kw"
    assert payload["totalResults"] == 1


@pytest.mark.asyncio
async def test_channel_is_an_authenticated_read_only_post_and_never_logs_the_source(monkeypatch):
    from src import web_api
    from src.api.youtube_browser_session import browser_session_middleware

    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "test-token")
    monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "test-key")
    events = []
    monkeypatch.setattr(operation_diagnostics, "emit_event", lambda *args, **kwargs: events.append(kwargs))
    channel_id = "UC" + "a" * 22
    channel = {
        "id": channel_id,
        "snippet": {"title": "Public title"},
        "contentDetails": {"relatedPlaylists": {"uploads": "UUabc"}},
    }
    api = AsyncMock(side_effect=[{"items": [channel]}, {"items": []}])
    monkeypatch.setattr(youtube_api, "_request_json", api)
    controller = _StubController()
    app = web.Application(
        middlewares=[
            browser_session_middleware,
            web_api.cors_middleware,
            web_api.session_token_middleware,
            operation_diagnostics.operation_diagnostics_middleware,
        ]
    )
    register_youtube_routes(app, controller=controller)
    app[APP_HTTP_SESSION] = object()
    path = "/api/youtube/channel"
    assert [route.method for route in app.router.routes() if route.resource.canonical == path] == ["POST"]
    headers = {"Origin": "http://tauri.localhost", "X-Scriber-Token": "test-token"}
    body = {"source": "https://youtube.com/@private/videos?si=discard"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.post(path, headers={**headers, "Origin": "https://example.com"}, json=body)).status == 403
        assert (await client.post(path, headers={"Origin": headers["Origin"]}, json=body)).status == 401
        api.assert_not_awaited()
        response = await client.post(path, headers=headers, json=body)
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {
            "channelId": channel_id,
            "title": "Public title",
            "url": f"https://www.youtube.com/channel/{channel_id}",
            "items": [],
        }
    assert controller.started == []
    assert api.await_count == 2
    assert api.await_args_list[0].args[2] == {
        "part": "snippet,contentDetails",
        "forHandle": "@private",
        "key": "test-key",
    }
    assert all(0 < request.kwargs["timeout"].total <= 10 for request in api.await_args_list)
    assert len(events) == 1
    assert events[0]["meta"] == {"method": "POST", "route": path, "status": 200}
    assert not any(value in str(events) for value in ("private", "discard", "test-key", "test-token"))


@pytest.mark.asyncio
async def test_channel_requires_a_bounded_json_object_and_key_before_api_access(monkeypatch):
    session = Mock()
    monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "")
    client = await _client(_StubController(), session=session)

    async def oversized():
        yield b'{"source":"@valid"}'
        yield b" " * 8192

    try:
        for data in (
            {"json": []},
            {"json": {}},
            {"json": {"source": 1}},
            {"json": {"source": " "}},
            {"json": {"source": "@valid", "key": "discard"}},
            {"json": {"source": "https://user:pass@youtube.com/@private"}},
            {"data": "not-json"},
            {"data": '{"source":"@valid"}'},
            {"data": b'{"source":', "headers": {"Content-Type": "application/json"}},
            {"data": b" " * 8193, "headers": {"Content-Type": "application/json"}},
            {"data": oversized(), "headers": {"Content-Type": "application/json"}},
        ):
            response = await client.post("/api/youtube/channel", **data)
            assert response.status == 400
            assert (await response.json())["code"] == "youtube_channel_invalid"
            assert "private" not in await response.text()
        missing = await client.post("/api/youtube/channel", json={"source": "@valid"})
        assert missing.status == 400
        assert (await missing.json())["code"] == "youtube_api_key_missing"
        session.get.assert_not_called()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_returns_fixed_failures_without_provider_or_user_input(monkeypatch):
    monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "private-key")
    log = Mock()
    monkeypatch.setattr(youtube_routes, "logger", log)
    session = Mock()
    client = await _client(_StubController(), session=session)
    try:
        for failure, status, code in (
            (ClientError, 502, "youtube_offline"),
            (TimeoutError, 504, "youtube_timeout"),
            (RuntimeError, 500, "youtube_api_error"),
        ):
            session.get.side_effect = failure("private-key @private-user")
            response = await client.post("/api/youtube/channel", json={"source": "@private-user"})
            assert response.status == status, f"{failure.__name__}"
            assert (await response.json())["code"] == code, f"{failure.__name__}"
            assert response.headers["Cache-Control"] == "no-store", f"{failure.__name__}"
            assert "private" not in await response.text(), f"{failure.__name__}"
        assert "private" not in str(log.mock_calls)
        log.exception.assert_not_called()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_search_is_a_bounded_private_post(monkeypatch):
    monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "test-key")
    log = Mock()
    monkeypatch.setattr(youtube_routes, "logger", log)
    api = AsyncMock(return_value={"items": []})
    monkeypatch.setattr(youtube_api, "_request_json", api)
    path = "/api/youtube/channel/search"
    client = await _client(_StubController(), session=object())
    try:
        for body in ([], {}, {"query": 1}, {"query": "  "}, {"query": "x" * 101}, {"query": "a", "source": "@b"}):
            response = await client.post(path, json=body)
            assert response.status == 400
            assert (await response.json())["code"] == "youtube_channel_invalid"
        assert (await client.get(path)).status == 405
        api.assert_not_awaited()

        response = await client.post(path, json={"query": "  Private \n Name "})
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {"items": []}
        assert api.await_args.args[2]["q"] == "Private Name"
        assert api.await_args.args[2]["type"] == "channel"
        api.assert_awaited_once()

        api.side_effect = RuntimeError("test-key Private Name")
        response = await client.post(path, json={"query": "Private Name"})
        assert response.status == 500
        assert "Private" not in await response.text()
        assert "Private" not in str(log.mock_calls)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_channel_limits_the_entire_lookup_even_if_one_request_stalls(monkeypatch):
    async def stalled(*args, **kwargs):
        await asyncio.Future()

    monkeypatch.setattr(youtube_routes.Config, "YOUTUBE_API_KEY", "test-key")
    monkeypatch.setattr(youtube_routes, "_CHANNEL_LOOKUP_SECONDS", 0.01)
    monkeypatch.setattr(youtube_api, "_request_json", stalled)
    client = await _client(_StubController(), session=object())
    try:
        async with asyncio.timeout(2):
            response = await client.post("/api/youtube/channel", json={"source": "@valid"})
        assert response.status == 504
        assert (await response.json())["code"] == "youtube_timeout"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_transcribe_maps_controller_failures_onto_status_codes():
    from src import cohere_model

    controller = _StubController()
    client = await _client(controller)
    try:
        accepted = await client.post("/api/youtube/transcribe", json={"url": "https://youtu.be/abc"})
        assert accepted.status == 200
        assert controller.started == [{"url": "https://youtu.be/abc"}]
        assert "admissionPending" not in await accepted.json()

        controller.admission_pending = True
        pending = await client.post("/api/youtube/transcribe", json={"url": "https://youtu.be/abc"})
        assert pending.status == 200
        assert (await pending.json())["admissionPending"] is True

        controller.error = ValueError("unsupported url")
        rejected = await client.post("/api/youtube/transcribe", json={})
        assert rejected.status == 400
        assert (await rejected.json())["message"] == "unsupported url"

        # A matching exception text alone cannot prove that admission failed.
        for error in ("private provider details", cohere_model.MISSING_ERROR):
            controller.error = RuntimeError(error)
            failed = await client.post("/api/youtube/transcribe", json={})
            assert failed.status == 500
            assert await failed.json() == {"message": "Failed to start YouTube transcription"}

        invalid = await client.post("/api/youtube/transcribe", data="not json")
        assert invalid.status == 400
    finally:
        await client.close()


def test_controller_and_record_adapters_match_the_youtube_ports(assert_protocol_contract):
    from src.web_api import ScriberWebController, TranscriptRecord

    assert_protocol_contract(
        YoutubeControllerPort,
        ScriberWebController,
        methods={"start_youtube_transcription"},
    )
    assert_protocol_contract(
        PublicRecordPort,
        TranscriptRecord,
        methods={"to_submission"},
        returns={"to_submission": dict[str, Any]},
    )
