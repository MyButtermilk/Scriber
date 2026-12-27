import asyncio
import os
import sys
import time
import types
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

from src import web_api
from src.api import youtube_routes
from src.api.youtube_browser_session import browser_session_middleware
from src.web_api import APP_SHUTDOWN_EVENT, ScriberWebController

pytestmark = pytest.mark.usefixtures("controller_database")


@pytest.mark.asyncio
async def test_youtube_session_credentials_require_the_existing_origin_and_token_lane(monkeypatch, tmp_path):
    from src.youtube_session import YouTubeSession

    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "session-test-token")
    monkeypatch.setattr(youtube_routes, "youtube_session", YouTubeSession())
    app = web.Application(middlewares=[web_api.cors_middleware, web_api.session_token_middleware])
    youtube_routes.register_youtube_routes(app, controller=types.SimpleNamespace())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        denied_origin = await client.post(
            "/api/youtube/session", headers={"Origin": "https://evil.example"}, json={"cookies": "unused"}
        )
        assert denied_origin.status == 403
        denied_token = await client.get("/api/youtube/session", headers={"Origin": "http://tauri.localhost"})
        assert denied_token.status == 401
        for method in ("get", "post", "delete"):
            call = getattr(client, method)
            assert (await call("/api/youtube/session/login", headers={"Origin": "https://evil.example"})).status == 403
            assert (
                await call("/api/youtube/session/login", headers={"Origin": "http://tauri.localhost"})
            ).status == 401
        assert youtube_routes.youtube_session.status() == {"connected": False}
    finally:
        await client.close()


def test_safe_youtube_thumbnail_url_allows_only_youtube_thumbnail_hosts():
    assert (
        youtube_routes.safe_thumbnail_url("https://i.ytimg.com/vi/abc123/hqdefault.jpg")
        == "https://i.ytimg.com/vi/abc123/hqdefault.jpg"
    )
    assert (
        youtube_routes.safe_thumbnail_url("https://img.youtube.com/vi/abc123/mqdefault.jpg")
        == "https://img.youtube.com/vi/abc123/mqdefault.jpg"
    )
    assert youtube_routes.safe_thumbnail_url("http://i.ytimg.com/vi/abc123/hqdefault.jpg") is None
    assert youtube_routes.safe_thumbnail_url("https://evil.example/vi/abc123/hqdefault.jpg") is None
    assert youtube_routes.safe_thumbnail_url("https://user:pass@i.ytimg.com/vi/abc123/hqdefault.jpg") is None
    assert youtube_routes.safe_thumbnail_url("https://i.ytimg.com:8443/vi/abc123/hqdefault.jpg") is None


def test_work_directory_component_cannot_escape_parent():
    component = web_api._safe_work_directory_component("../../outside")
    assert "/" not in component
    assert "\\" not in component
    assert len(component) == 32
    assert web_api._safe_work_directory_component("safe-id_123") == "safe-id_123"


@pytest.mark.asyncio
async def test_youtube_search_resolves_live_url_as_direct_video(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(web_api.Config, "YOUTUBE_API_KEY", "test-key", raising=False)
    captured: dict[str, str] = {}

    async def fake_get_video_by_id(api_key, video_id, *, session, timeout=None):
        captured["api_key"] = api_key
        captured["video_id"] = video_id
        return {
            "videoId": video_id,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "title": "Live Video",
            "description": "",
            "channelTitle": "Channel",
            "publishedAt": "2026-06-17T00:00:00Z",
            "thumbnailUrl": "",
            "duration": "00:00",
            "durationSeconds": 0,
        }

    async def fail_search_youtube_videos(*args, **kwargs):
        raise AssertionError("direct YouTube URLs must not be sent to search")

    monkeypatch.setattr(youtube_routes, "get_video_by_id", fake_get_video_by_id)
    monkeypatch.setattr(youtube_routes, "search_youtube_videos", fail_search_youtube_videos)

    app = web.Application()
    app[youtube_routes.APP_HTTP_SESSION] = object()
    youtube_routes.register_youtube_routes(app, controller=types.SimpleNamespace())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get(
            "/api/youtube/search",
            params={"q": "https://www.youtube.com/live/-Ppvp4uM7Kw?si=S_S3vpkqR6rw5t5T"},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 200
    assert captured == {"api_key": "test-key", "video_id": "-Ppvp4uM7Kw"}
    assert payload["items"][0]["videoId"] == "-Ppvp4uM7Kw"
    assert payload["items"][0]["url"] == "https://www.youtube.com/watch?v=-Ppvp4uM7Kw"


@pytest.mark.asyncio
async def test_youtube_search_rejects_unknown_youtube_url_shape(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(web_api.Config, "YOUTUBE_API_KEY", "test-key", raising=False)

    async def fail_search_youtube_videos(*args, **kwargs):
        raise AssertionError("unsupported YouTube URL shapes must not be sent to search")

    monkeypatch.setattr(youtube_routes, "search_youtube_videos", fail_search_youtube_videos)

    app = web.Application()
    app[youtube_routes.APP_HTTP_SESSION] = object()
    youtube_routes.register_youtube_routes(app, controller=types.SimpleNamespace())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get(
            "/api/youtube/search",
            params={"q": "https://www.youtube.com/channel/example"},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 400
    assert payload == {
        "message": web_api.UNSUPPORTED_YOUTUBE_URL_MESSAGE,
        "code": "unsupported_youtube_url",
    }


@pytest.mark.asyncio
async def test_live_mic_toggle_acknowledges_stop_without_waiting(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._is_listening = True
    stop = create_autospec(ctl.request_background_stop_listening, return_value=True)
    monkeypatch.setattr(ctl, "request_background_stop_listening", stop)
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        response = await client.post("/api/live-mic/toggle")
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 202
    stop.assert_called_once_with(dictation_target=None)
    assert payload["stopAccepted"] is True
    assert payload["finalizing"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "post_process"),
    [
        ("/api/live-mic/start", False),
        ("/api/live-mic/toggle-post-processing", True),
    ],
)
async def test_live_mic_start_binds_explicit_tauri_hotkey_marker_to_request(
    monkeypatch,
    tmp_path,
    path: str,
    post_process: bool,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    run_id = "7de1a48651d44f859042b7cbcb30da52"
    monkeypatch.setenv("SCRIBER_TAURI_BENCHMARK_HOTKEY_RUN_ID", run_id)
    timestamp_ns = time.perf_counter_ns()
    marker = {
        "schemaVersion": 1,
        "marker": "hotkey_received",
        "source": "tauri_global_shortcut",
        "runId": run_id,
        "sampleId": "2b3022ee3f404333a1156da089a24962",
        "processId": os.getppid(),
        "qpcTicks": timestamp_ns,
        "qpcFrequency": 1_000_000_000,
        "timestampNs": timestamp_ns,
    }
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl.start_listening = AsyncMock(return_value=None)  # type: ignore[method-assign]
    client = TestClient(TestServer(web_api.create_app(ctl)))
    await client.start_server()
    try:
        response = await client.post(
            path,
            json={"benchmarkHotkeyMarker": marker},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 200, payload
    if post_process:
        ctl.start_listening.assert_awaited_once_with(
            post_process=True,
            tauri_hotkey_marker=marker,
        )
    else:
        ctl.start_listening.assert_awaited_once_with(
            tauri_hotkey_marker=marker,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "exception_type"),
    [
        ("/api/live-mic/start", ModuleNotFoundError),
        ("/api/live-mic/toggle-post-processing", RuntimeError),
    ],
)
async def test_live_mic_start_runtime_failures_are_structured_and_cors_safe(
    monkeypatch,
    tmp_path,
    path: str,
    exception_type: type[Exception],
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl.start_listening = AsyncMock(  # type: ignore[method-assign]
        side_effect=exception_type("No module named 'pipecat.transports.base_input' in C:\\private\\runtime")
    )
    client = TestClient(TestServer(web_api.create_app(ctl)))
    await client.start_server()
    try:
        response = await client.post(
            path,
            headers={"Origin": "http://tauri.localhost"},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 503
    assert response.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
    assert payload == {
        "apiVersion": web_api.REST_API_VERSION,
        "type": "error",
        "title": "Live microphone unavailable",
        "message": (
            "Scriber could not load the live microphone runtime. Restart or reinstall Scriber, then try again."
        ),
        "category": "runtime_unavailable",
        "code": "live_mic_runtime_unavailable",
        "retryable": False,
    }
    assert "pipecat" not in str(payload).lower()
    assert "private" not in str(payload).lower()
    ctl.start_listening.assert_awaited_once()


@pytest.mark.asyncio
async def test_unexpected_api_failures_are_json_and_keep_cors_headers(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl.get_settings = MagicMock(  # type: ignore[method-assign]
        side_effect=RuntimeError("C:\\private\\secret runtime detail")
    )
    app = web_api.create_app(ctl)
    # The extension lane passes all ordinary API requests through unchanged.
    assert tuple(app.middlewares)[:2] == (browser_session_middleware, web_api.cors_middleware)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get(
            "/api/settings",
            headers={"Origin": "http://tauri.localhost"},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 500
    assert response.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
    assert response.content_type == "application/json"
    assert payload == {
        "apiVersion": web_api.REST_API_VERSION,
        "type": "error",
        "title": "Request failed",
        "message": "Scriber could not complete this request. Please try again.",
        "category": "internal_error",
        "code": "internal_server_error",
        "retryable": True,
    }
    assert "private" not in str(payload).lower()


@pytest.mark.asyncio
async def test_live_mic_rejects_tauri_marker_outside_explicit_benchmark_runtime(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SCRIBER_TAURI_BENCHMARK_HOTKEY_RUN_ID", raising=False)
    timestamp_ns = time.perf_counter_ns()
    marker = {
        "schemaVersion": 1,
        "marker": "hotkey_received",
        "source": "tauri_global_shortcut",
        "runId": "7de1a48651d44f859042b7cbcb30da52",
        "sampleId": "2b3022ee3f404333a1156da089a24962",
        "processId": os.getppid(),
        "qpcTicks": timestamp_ns,
        "qpcFrequency": 1_000_000_000,
        "timestampNs": timestamp_ns,
    }
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl.start_listening = AsyncMock(return_value=None)  # type: ignore[method-assign]
    client = TestClient(TestServer(web_api.create_app(ctl)))
    await client.start_server()
    try:
        response = await client.post(
            "/api/live-mic/start",
            json={"benchmarkHotkeyMarker": marker},
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 400
    assert "disabled" in payload["message"]
    ctl.start_listening.assert_not_awaited()


@pytest.mark.asyncio
async def test_live_mic_stop_request_is_immediate_idempotent_and_never_restarts(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._is_listening = True
    ctl._session_id = "live-session"
    stop_entered = asyncio.Event()
    finish_stop = asyncio.Event()
    stop_calls = 0

    async def controlled_stop(*, expected_session_id):
        nonlocal stop_calls
        assert expected_session_id is None
        stop_calls += 1
        ctl._is_listening = False
        ctl._is_stopping = True
        stop_entered.set()
        await finish_stop.wait()
        ctl._is_stopping = False

    ctl.stop_listening = controlled_stop  # type: ignore[method-assign]
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        first = await asyncio.wait_for(
            client.post("/api/live-mic/stop-request"),
            timeout=5.0,
        )
        first_payload = await first.json()
        await asyncio.wait_for(stop_entered.wait(), timeout=5.0)

        duplicate = await asyncio.wait_for(
            client.post("/api/live-mic/stop-request"),
            timeout=5.0,
        )
        duplicate_payload = await duplicate.json()

        assert first.status == 202
        assert first_payload["stopAccepted"] is True
        assert first_payload["stopScheduled"] is True
        assert first_payload["alreadyFinalizing"] is False
        assert first_payload["alreadyStopped"] is False
        assert first_payload["finalizing"] is True
        assert first_payload["sessionId"] == "live-session"
        assert duplicate.status == 202
        assert duplicate_payload["stopAccepted"] is True
        assert duplicate_payload["stopScheduled"] is False
        assert duplicate_payload["alreadyFinalizing"] is True
        assert duplicate_payload["alreadyStopped"] is False
        assert duplicate_payload["finalizing"] is True
        assert stop_calls == 1
        assert ctl._pending_hotkey_toggle is False

        background_stop = ctl._background_stop_task
        assert background_stop is not None
        finish_stop.set()
        await asyncio.wait_for(asyncio.shield(background_stop), timeout=5.0)
        await asyncio.sleep(0)

        stopped = await client.post("/api/live-mic/stop-request")
        stopped_payload = await stopped.json()
        assert stopped.status == 202
        assert stopped_payload["stopAccepted"] is True
        assert stopped_payload["stopScheduled"] is False
        assert stopped_payload["alreadyFinalizing"] is False
        assert stopped_payload["alreadyStopped"] is True
        assert stopped_payload["finalizing"] is False
        assert stop_calls == 1
    finally:
        finish_stop.set()
        await client.close()


@pytest.mark.asyncio
async def test_live_mic_toggle_propagates_start_rejection(monkeypatch, tmp_path):
    endpoint = "/api/live-mic/toggle"
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    ctl._voice_enrollment_active = True
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        response = await client.post(endpoint)
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 400
    assert payload["code"] == "voice_enrollment_active"
    assert payload["message"] == ("Wait for the Voice Library sample to finish before starting Live Mic.")
    assert ctl.get_state()["listening"] is False


def _fake_local_model_module(*, kind: str, model_id: str = "local-smoke-model", available: bool = True):
    module = types.ModuleType(f"src.{kind}_stt")
    state = {"downloading": False, "downloaded": False, "deleted": False}
    info = {
        "name": "Local Smoke Model",
        "description": "Synthetic local model for route contracts",
        "languages": ["en"],
        "size_mb": 42,
        "size_mb_by_quantization": {"int8": 21, "fp32": 42},
        "supported_quantizations": ["int8", "fp32"],
    }

    def get_model_info(candidate):
        return info if candidate == model_id else None

    def get_model_status(candidate, **_kwargs):
        assert candidate == model_id
        return {
            "downloaded": state["downloaded"],
            "status": "ready" if state["downloaded"] else "not_downloaded",
            "progress": 100.0 if state["downloaded"] else 0.0,
            "message": "ready" if state["downloaded"] else "not downloaded",
        }

    def is_model_downloading(candidate):
        assert candidate == model_id
        return state["downloading"]

    async def download_model(candidate, **kwargs):
        assert candidate == model_id
        progress = kwargs.get("on_progress")
        if callable(progress):
            progress(100.0, "download complete")
        state["downloaded"] = True
        return True

    def delete_model(candidate, **_kwargs):
        assert candidate == model_id
        deleted = state["deleted"]
        state["deleted"] = True
        return deleted

    def is_available():
        return available

    def list_available_models(**_kwargs):
        return [{"id": model_id, **info, "downloaded": state["downloaded"]}]

    module.get_model_info = get_model_info
    module.get_model_status = get_model_status
    module.is_model_downloading = is_model_downloading
    module.download_model = download_model
    module.delete_model = delete_model
    if kind == "onnx":
        module.is_onnx_available = is_available
    else:
        module.is_nemo_available = is_available
    module.list_available_models = list_available_models
    module._state = state
    module._model_id = model_id
    return module


@pytest.mark.asyncio
async def test_local_model_routes_handle_invalid_and_boundary_states(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    onnx_module = _fake_local_model_module(kind="onnx", model_id="onnx-smoke")
    monkeypatch.setitem(sys.modules, "src.onnx_stt", onnx_module)

    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        missing_onnx = await client.post("/api/onnx/download", json={})
        unknown_onnx = await client.post("/api/onnx/download", json={"modelId": "unknown"})
        onnx_module._state["downloading"] = True
        busy_onnx = await client.post("/api/onnx/download", json={"modelId": "onnx-smoke"})
        onnx_module._state["downloading"] = False
        not_cached_onnx = await client.delete("/api/onnx/models/onnx-smoke?quantization=int8")

        payloads = {
            "missing_onnx": await missing_onnx.json(),
            "unknown_onnx": await unknown_onnx.json(),
            "busy_onnx": await busy_onnx.json(),
            "not_cached_onnx": await not_cached_onnx.json(),
        }
    finally:
        await client.close()
        ctl.shutdown()

    assert missing_onnx.status == 400
    assert payloads["missing_onnx"]["message"] == "Missing modelId"
    assert unknown_onnx.status == 404
    assert payloads["unknown_onnx"]["message"] == "Unknown model"
    assert busy_onnx.status == 409
    assert payloads["busy_onnx"]["message"] == "Download already in progress"
    assert payloads["busy_onnx"]["modelId"] == "onnx-smoke"
    assert not_cached_onnx.status == 404
    assert payloads["not_cached_onnx"]["message"] == "Model not found in cache"


class _FakeTransport:
    def __init__(self, peername=("127.0.0.1", 12345)):
        self._peername = peername

    def get_extra_info(self, name):
        if name == "peername":
            return self._peername
        return None


class _FakeRequest:
    def __init__(self, *, headers=None, query=None, peername=("127.0.0.1", 12345)):
        self.headers = headers or {}
        self.query = query or {}
        self.transport = _FakeTransport(peername)


class _FakeThumbnailContent:
    def __init__(self, body: bytes, *, chunk_size: int | None = None):
        self._body = body
        self._chunk_size = chunk_size

    async def read(self, limit: int) -> bytes:
        if not self._body:
            return b""
        size = len(self._body)
        if limit >= 0:
            size = min(size, limit)
        if self._chunk_size:
            size = min(size, self._chunk_size)
        chunk = self._body[:size]
        self._body = self._body[size:]
        return chunk


class _FakeThumbnailResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        content_type: str = "image/jpeg",
        body: bytes = b"jpg",
        chunk_size: int | None = None,
        location: str | None = None,
        content_length: int | None = None,
    ):
        self.status = status
        self.headers = {"Content-Type": content_type}
        if location is not None:
            self.headers["Location"] = location
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self.content = _FakeThumbnailContent(body, chunk_size=chunk_size)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeThumbnailSession:
    def __init__(self, response: _FakeThumbnailResponse | list[_FakeThumbnailResponse]):
        self.responses = list(response) if isinstance(response, list) else [response]
        self.urls: list[str] = []
        self.closed = False

    def get(self, url: str, *, timeout=None, allow_redirects=True):
        assert allow_redirects is False
        self.urls.append(url)
        return self.responses.pop(0)

    async def close(self):
        self.closed = True


def test_session_token_accepts_header_authorization_and_query():
    assert web_api._request_has_valid_session_token(
        _FakeRequest(headers={"X-Scriber-Token": "secret"}),
        "secret",
    )
    assert web_api._request_has_valid_session_token(
        _FakeRequest(headers={"Authorization": "Bearer secret"}),
        "secret",
    )
    assert web_api._request_has_valid_session_token(
        _FakeRequest(query={"scriberToken": "secret"}),
        "secret",
    )
    assert not web_api._request_has_valid_session_token(
        _FakeRequest(headers={"X-Scriber-Token": "wrong"}),
        "secret",
    )


@pytest.mark.asyncio
async def test_backend_autostart_routes_do_not_mutate_legacy_registry(monkeypatch, tmp_path):
    monkeypatch.delenv("SCRIBER_SESSION_TOKEN", raising=False)
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        status_response = await client.get("/api/autostart")
        update_response = await client.post("/api/autostart", json={"enabled": True})

        assert status_response.status == 200
        assert await status_response.json() == {
            "enabled": False,
            "available": False,
            "message": "Desktop autostart is managed by the Tauri shell",
        }
        assert update_response.status == 409
        assert (await update_response.json())["available"] is False
    finally:
        await client.close()
        ctl.shutdown()


def test_request_microphone_refresh_forwards_native_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(web_api.DeviceMonitor, "start", lambda self: None)
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "0")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    loop = asyncio.new_event_loop()
    ctl = ScriberWebController(loop)
    captured: list[dict] = []

    def request_native_refresh(hint):
        captured.append(hint)
        return {"scheduled": True, "ignored": False, "deviceMonitor": "running"}

    monkeypatch.setattr(ctl._device_monitor, "request_native_refresh", request_native_refresh)

    try:
        result = ctl.request_microphone_refresh(
            {
                "source": "tauri",
                "eventKind": "device_added",
                "flow": "1",
                "role": "console",
                "endpointIdHash": "abc123",
                "nativeTimestampMs": 1234.7,
            }
        )
    finally:
        loop.close()

    assert result == {"scheduled": True, "ignored": False, "deviceMonitor": "running"}
    assert captured == [
        {
            "source": "tauri",
            "eventKind": "device_added",
            "flow": "capture",
            "role": "console",
            "endpointIdHash": "abc123",
            "forcePortAudioRefresh": True,
            "nativeTimestampMs": 1234,
        }
    ]


def test_loopback_request_detection():
    assert web_api._is_loopback_request(_FakeRequest(peername=("127.0.0.1", 12345)))
    assert web_api._is_loopback_request(_FakeRequest(peername=("::1", 12345)))
    assert web_api._is_loopback_request(_FakeRequest(peername=("::ffff:127.0.0.1", 12345)))
    assert not web_api._is_loopback_request(_FakeRequest(peername=("10.0.0.2", 12345)))


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "::1",
        "[::1]",
        "::ffff:127.0.0.1",
        "localhost",
    ],
)
def test_loopback_server_bind_does_not_require_a_session_token(host):
    web_api._validate_server_bind_security(host, "")


@pytest.mark.parametrize(
    ("host", "token"),
    [
        ("0.0.0.0", ""),
        ("::", ""),
        ("10.0.0.2", ""),
        ("scriber.local", ""),
        ("0.0.0.0", "short-token"),
        ("0.0.0.0", "x" * 31),
    ],
)
def test_non_loopback_server_bind_rejects_missing_or_short_session_token(
    host,
    token,
):
    with pytest.raises(RuntimeError, match="at least 32 bytes"):
        web_api._validate_server_bind_security(host, token)


def test_non_loopback_server_bind_accepts_a_32_byte_session_token():
    web_api._validate_server_bind_security("0.0.0.0", "x" * 32)


@pytest.mark.asyncio
async def test_update_readiness_blocks_work_and_detects_a_completed_capture(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    waiting = asyncio.get_running_loop().create_future()
    blocked = {"idle": False, "revision": None}
    try:
        # A readiness read must never serialize the current transcript.
        monkeypatch.setattr(ctl, "get_state", MagicMock(side_effect=AssertionError))
        initial = await ctl.get_update_readiness()
        assert initial["idle"] and await ctl.get_update_readiness() == initial
        ctl._uncertain_job_commits["unresolved"] = "exact-job"
        assert not ctl._running_tasks
        assert await ctl.get_update_readiness() == blocked
        ctl._uncertain_job_commits.clear()
        assert await ctl.get_update_readiness() == initial
        for field in (
            "_is_listening",
            "_is_stopping",
            "_pending_live_mic_start",
            "_pending_live_mic_native_cleanup",
            "_live_mic_start_in_progress_generation",
            "_voice_enrollment_active",
            "_live_transcribing_visible",
            "_meeting_device_test_active",
            "_shutting_down",
        ):
            with monkeypatch.context() as patch:
                patch.setattr(ctl, field, True)
                assert await ctl.get_update_readiness() == blocked, field
        for tasks in (
            ctl._running_tasks,
            ctl._summary_tasks,
            ctl._meeting_tasks,
            ctl._meeting_import_tasks,
            ctl._meeting_import_upload_tasks,
        ):
            tasks["pending"] = waiting
            assert await ctl.get_update_readiness() == blocked
            tasks.pop("pending")
        ctl._live_mic_finalizer_tasks.add(waiting)
        assert await ctl.get_update_readiness() == blocked
        waiting.set_result(None)
        with monkeypatch.context() as patch:
            patch.setattr(ctl._meeting_store, "active", lambda: {"state": "paused"})
            assert await ctl.get_update_readiness() == blocked
        for state in (
            web_api.RecordingState.INITIALIZING,
            web_api.RecordingState.RECORDING,
            web_api.RecordingState.FINALIZING,
        ):
            ctl._recording_state_machine.transition(state)
            assert await ctl.get_update_readiness() == blocked
        ctl._recording_state_machine.transition(web_api.RecordingState.COMPLETED)
        assert await ctl.get_update_readiness() == initial
        store = ctl._audio_admission_store
        claim = store.acquire(owner_kind="live_mic", owner_id="fixture", controller_id="other")
        assert await ctl.get_update_readiness() == blocked
        assert store.release(claim)
        after = await ctl.get_update_readiness()
        assert after["idle"] and after["revision"] != initial["revision"]
        monkeypatch.setattr(ctl, "_audio_controller_id", "new-controller")
        assert (await ctl.get_update_readiness())["revision"] != after["revision"]
    finally:
        waiting.cancel()
        ctl.close_persistence_stores()


@pytest.mark.asyncio
async def test_conditional_shutdown_excludes_queued_hotkeys_recovery_and_later_http_starts(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "fixture")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    controller = ScriberWebController(asyncio.get_running_loop())
    audio = MagicMock(side_effect=AssertionError("unexpected capture admission"))
    recovery = AsyncMock(side_effect=AssertionError("unexpected retry scan"))
    monkeypatch.setattr(controller._audio_admission_store, "acquire", audio)
    monkeypatch.setattr(controller, "_resume_pending_jobs_unlocked", recovery)
    app = web_api.create_app(controller)
    stop = asyncio.Event()
    app[APP_SHUTDOWN_EVENT] = stop
    headers = {"X-Scriber-Token": "fixture"}
    path = "/api/runtime/update-reservation"
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        initial = await controller.get_update_readiness()
        body = {"apiVersion": "1", "revision": initial["revision"]}
        # No device or provider is touched. These commands are waiting for
        # their lock before either has a durable generation or running task.
        for lock, command in (
            (controller._listening_lock, controller.start_listening),
            (controller._resume_jobs_lock, controller.resume_pending_jobs),
        ):
            async with lock:
                waiting = asyncio.create_task(command())
                try:
                    await asyncio.sleep(0)
                    assert not waiting.done()
                    assert await controller.get_update_readiness() == {"idle": False, "revision": None}
                    assert (await client.post(path, headers=headers, json=body)).status == 409
                    assert not stop.is_set()
                finally:
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
            assert await controller.get_update_readiness() == initial

        assert (await client.post(path, headers=headers, json=body)).status == 200
        assert stop.is_set()
        for action in (
            "/api/live-mic/toggle",
            "/api/live-mic/start",
            "/api/live-mic/toggle-post-processing",
            "/api/meetings",
            "/api/file/transcribe",
            "/api/youtube/transcribe",
        ):
            response = await client.post(action, headers=headers)
            assert response.status == 409 and (await response.json())["message"] == "Desktop update in progress"
        assert await controller.start_listening() is None
        assert await controller.resume_pending_jobs() == 0
        audio.assert_not_called()
        recovery.assert_not_awaited()
        assert (await client.post("/api/runtime/shutdown", headers=headers)).status == 200
    finally:
        await client.close()
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_update_and_autonomous_podcast_claim_share_the_controller_gate(monkeypatch, tmp_path):
    from src.api.podcast_routes import _LAZY_PODCASTS

    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "fixture")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    controller = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(controller)
    stop = asyncio.Event()
    app[APP_SHUTDOWN_EVENT] = stop
    client = TestClient(TestServer(app))
    await client.start_server()
    started = asyncio.Event()

    async def hold_episode(_episode):
        started.set()
        await asyncio.Event().wait()

    try:
        # Use the production factory and exactly one worker, without starting
        # a feed refresh, network download or transcription.
        service = app[_LAZY_PODCASTS](False)
        claim = MagicMock(return_value={"id": "test"})
        monkeypatch.setattr(service, "_startup_delay", 0)
        monkeypatch.setattr(service, "_ensure_ready", AsyncMock())
        monkeypatch.setattr(service._store, "claim", claim)
        monkeypatch.setattr(service, "_process_episode", hold_episode)
        snapshot = await controller.get_update_readiness()
        worker = asyncio.create_task(service._run())
        try:
            await asyncio.wait_for(started.wait(), 5)
            assert not (await controller.get_update_readiness())["idle"]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        assert await controller.get_update_readiness() == snapshot
        result = await client.post(
            "/api/runtime/update-reservation",
            headers={"X-Scriber-Token": "fixture"},
            json={"apiVersion": "1", "revision": snapshot["revision"]},
        )
        assert result.status == 200 and stop.is_set()
        await asyncio.wait_for(service._run(), 5)
        claim.assert_called_once()
    finally:
        await client.close()
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_session_token_middleware_and_shutdown_endpoint(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "secret")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)
    shutdown_event = asyncio.Event()
    app[APP_SHUTDOWN_EVENT] = shutdown_event

    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        health = await client.get("/api/health")
        assert health.status == 200

        unauthorized = await client.get("/api/runtime")
        assert unauthorized.status == 401

        authorized = await client.get("/api/runtime?scriberToken=secret")
        assert authorized.status == 200
        payload = await authorized.json()
        assert payload["featureFlags"]["sessionTokenRequired"] is True

        path = "/api/runtime/update-readiness"
        assert (await client.get(path)).status == 401
        snapshot = await client.get(path, headers={"X-Scriber-Token": "secret"})
        data = await snapshot.json()
        assert snapshot.status == 200 and snapshot.headers["Cache-Control"] == "no-store"
        assert set(data) == {"apiVersion", "idle", "revision"}
        assert data["apiVersion"] == "1" and data["idle"] is True and len(data["revision"]) == 64
        assert ctl._audio_controller_id not in data["revision"]

        frontend_ready_unauthorized = await client.get("/api/runtime/frontend-ready")
        assert frontend_ready_unauthorized.status == 401

        frontend_ready = await client.post(
            "/api/runtime/frontend-ready",
            headers={"X-Scriber-Token": "secret", "Origin": "http://tauri.localhost"},
            json={
                "apiVersion": "1",
                "tauriRuntime": True,
                "backendBaseUrl": "http://127.0.0.1:8765",
                "locationOrigin": "http://tauri.localhost",
                "path": "/",
            },
        )
        assert frontend_ready.status == 200
        frontend_payload = await frontend_ready.json()
        assert frontend_payload["ready"] is True
        assert frontend_payload["lastSeen"]["tauriRuntime"] is True
        assert frontend_payload["lastSeen"]["backendBaseUrl"] == "http://127.0.0.1:8765"
        assert frontend_payload["lastSeen"]["origin"] == "http://tauri.localhost"

        frontend_ready_invalid = await client.post(
            "/api/runtime/frontend-ready",
            headers={"X-Scriber-Token": "secret", "Origin": "http://tauri.localhost"},
            json={
                "tauriRuntime": True,
                "backendBaseUrl": "http://127.0.0.1:8765",
                "locationOrigin": "http://tauri.localhost",
                "path": "/",
            },
        )
        assert frontend_ready_invalid.status == 400

        frontend_ready_get = await client.get(
            "/api/runtime/frontend-ready?scriberToken=secret",
            headers={"Origin": "http://tauri.localhost"},
        )
        assert frontend_ready_get.status == 200
        assert (await frontend_ready_get.json())["lastSeen"]["locationOrigin"] == "http://tauri.localhost"

        frontend_performance_unauthorized = await client.get("/api/runtime/frontend-performance")
        assert frontend_performance_unauthorized.status == 401
        frontend_performance_flush_unauthorized = await client.post(
            "/api/runtime/frontend-performance/flush-request",
            json={"apiVersion": "1", "sourceInstanceId": "webview-123"},
        )
        assert frontend_performance_flush_unauthorized.status == 401

        frontend_performance = await client.post(
            "/api/runtime/frontend-performance",
            headers={"X-Scriber-Token": "secret", "Origin": "http://tauri.localhost"},
            json={
                "apiVersion": "1",
                "sourceInstanceId": "webview-123",
                "observerSupported": True,
                "windowStartedAtMs": 100.0,
                "observedAtMs": 800.0,
                "droppedEntries": 0,
                "heartbeatSequence": 0,
                "entries": [
                    {"sequence": 1, "startTimeMs": 200.0, "durationMs": 250.0},
                ],
            },
        )
        assert frontend_performance.status == 200
        performance_payload = await frontend_performance.json()
        assert performance_payload["window"]["count"] == 1
        assert performance_payload["window"]["maxDurationMs"] == 250.0
        assert "url" not in str(performance_payload).lower()
        assert "attribution" not in str(performance_payload).lower()

        flush_request = await client.post(
            "/api/runtime/frontend-performance/flush-request",
            headers={"X-Scriber-Token": "secret"},
            json={"apiVersion": "1", "sourceInstanceId": "webview-123"},
        )
        assert flush_request.status == 202
        flush_payload = await flush_request.json()
        assert flush_payload["heartbeatSequence"] == 1
        assert flush_payload["requestedAfterFrontendUptimeMs"] == 800.0

        changed_source_flush = await client.post(
            "/api/runtime/frontend-performance/flush-request",
            headers={"X-Scriber-Token": "secret"},
            json={"apiVersion": "1", "sourceInstanceId": "another-webview"},
        )
        assert changed_source_flush.status == 409

        frontend_performance_delta = await client.get(
            "/api/runtime/frontend-performance?afterSequence=1&sourceInstanceId=webview-123",
            headers={"X-Scriber-Token": "secret"},
        )
        assert frontend_performance_delta.status == 200
        delta_payload = await frontend_performance_delta.json()
        assert delta_payload["window"]["count"] == 0
        assert delta_payload["window"]["maxDurationMs"] == 0.0

        frontend_performance_invalid = await client.get(
            "/api/runtime/frontend-performance?afterSequence=-1",
            headers={"X-Scriber-Token": "secret"},
        )
        assert frontend_performance_invalid.status == 400

        support_unauthorized = await client.post("/api/runtime/support-bundle")
        assert support_unauthorized.status == 401

        support = await client.post("/api/runtime/support-bundle", headers={"X-Scriber-Token": "secret"})
        assert support.status == 200
        assert (await support.read()).startswith(b"PK")

        post_processing_unauthorized = await client.get("/api/runtime/post-processing-diagnostics")
        assert post_processing_unauthorized.status == 401

        ctl._record_post_processing_diagnostic(
            {
                "sessionIdPrefix": "abcdef12",
                "model": "google/gemini-2.5-flash-lite:nitro",
                "status": "success",
                "rawChars": 12,
            }
        )
        post_processing = await client.get(
            "/api/runtime/post-processing-diagnostics?limit=5",
            headers={"X-Scriber-Token": "secret"},
        )
        assert post_processing.status == 200
        post_processing_payload = await post_processing.json()
        assert post_processing_payload["apiVersion"] == "1"
        assert post_processing_payload["latest"]["sessionIdPrefix"] == "abcdef12"

        logs_unauthorized = await client.get("/api/runtime/logs")
        assert logs_unauthorized.status == 401

        log_dir = tmp_path / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "zz-test-debug.log").write_text(
            "... 12:34:56.789 ERROR [web_api    ] [------] [web_api        ] failed with OPENAI_API_KEY=secret-value\n",
            encoding="utf-8",
        )
        logs = await client.get("/api/runtime/logs?limit=10", headers={"X-Scriber-Token": "secret"})
        assert logs.status == 200
        logs_payload = await logs.json()
        assert logs_payload["apiVersion"] == "1"
        test_entry = next(item for item in logs_payload["items"] if item["source"] == "zz-test-debug.log")
        assert test_entry["level"] == "ERROR"
        assert "secret-value" not in test_entry["message"]
        assert "[REDACTED]" in test_entry["message"]

        clear_logs_unauthorized = await client.delete("/api/runtime/logs")
        assert clear_logs_unauthorized.status == 401

        clear_logs = await client.delete("/api/runtime/logs", headers={"X-Scriber-Token": "secret"})
        assert clear_logs.status == 200
        clear_logs_payload = await clear_logs.json()
        assert clear_logs_payload["apiVersion"] == "1"
        assert clear_logs_payload["ok"] is True
        assert "zz-test-debug.log" in clear_logs_payload["clearedSources"]
        assert "failed with" in (log_dir / "zz-test-debug.log").read_text(encoding="utf-8")
        logs_after_clear = await client.get("/api/runtime/logs?limit=10", headers={"X-Scriber-Token": "secret"})
        assert logs_after_clear.status == 200
        logs_after_clear_payload = await logs_after_clear.json()
        assert not any(item["source"] == "zz-test-debug.log" for item in logs_after_clear_payload["items"])

        with (log_dir / "zz-test-debug.log").open("a", encoding="utf-8") as handle:
            handle.write("... 12:34:57.000 INFO  [web_api    ] [------] [web_api        ] after clear\n")
        logs_after_append = await client.get("/api/runtime/logs?limit=10", headers={"X-Scriber-Token": "secret"})
        assert logs_after_append.status == 200
        logs_after_append_payload = await logs_after_append.json()
        assert any(
            item["source"] == "zz-test-debug.log" and "after clear" in item["message"]
            for item in logs_after_append_payload["items"]
        )

        shutdown_unauthorized = await client.post("/api/runtime/shutdown")
        assert shutdown_unauthorized.status == 401

        shutdown = await client.post("/api/runtime/shutdown", headers={"X-Scriber-Token": "secret"})
        assert shutdown.status == 200
        assert shutdown_event.is_set()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_session_token_middleware_protects_api_and_ws_routes(monkeypatch, tmp_path):
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "secret")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path))
    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)

    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        with pytest.raises(WSServerHandshakeError) as ws_error:
            await client.ws_connect("/ws")
        assert ws_error.value.status == 401

        for method, path, kwargs in (
            ("post", "/api/live-mic/start", {}),
            ("post", "/api/live-mic/stop", {}),
            ("post", "/api/live-mic/stop-request", {}),
            ("post", "/api/live-mic/toggle", {}),
            ("get", "/api/settings", {}),
            ("put", "/api/settings", {"json": {"micAlwaysOn": False}}),
            ("get", "/api/transcripts", {}),
            ("get", "/api/transcripts/not-found", {}),
            ("get", "/api/onnx/models", {}),
            ("post", "/api/onnx/download", {"json": {"modelId": "base"}}),
            ("delete", "/api/onnx/models/base", {}),
        ):
            response = await getattr(client, method)(path, **kwargs)
            assert response.status == 401, (method, path)

        settings_with_query_token = await client.get("/api/settings?scriberToken=secret")
        assert settings_with_query_token.status == 200
    finally:
        await client.close()
        ctl.shutdown()


@pytest.mark.asyncio
async def test_static_frontend_routes_do_not_bypass_api_session_token(monkeypatch, tmp_path):
    frontend = tmp_path / "frontend"
    assets = frontend / "assets"
    assets.mkdir(parents=True)
    (frontend / "index.html").write_text("<html><body>Scriber App</body></html>", encoding="utf-8")
    (assets / "app.js").write_text("console.log('scriber')", encoding="utf-8")

    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "secret")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")
    monkeypatch.setenv("SCRIBER_FRONTEND_DIST_DIR", str(frontend))

    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        index = await client.get("/")
        assert index.status == 200
        assert "Scriber App" in await index.text()

        spa_route = await client.get("/settings")
        assert spa_route.status == 200
        assert "Scriber App" in await spa_route.text()

        asset = await client.get("/assets/app.js")
        assert asset.status == 200
        assert "scriber" in await asset.text()

        missing_asset = await client.get("/assets/missing.js")
        assert missing_asset.status == 404

        bare_api = await client.get("/api")
        assert bare_api.status == 404

        api_without_token = await client.get("/api/runtime")
        assert api_without_token.status == 401

        api_with_token = await client.get("/api/runtime", headers={"X-Scriber-Token": "secret"})
        assert api_with_token.status == 200

        nested_ws = await client.get("/ws/not-a-real-websocket")
        assert nested_ws.status == 404
    finally:
        await client.close()
        ctl.shutdown()


@pytest.mark.asyncio
async def test_tauri_origin_can_fetch_health(monkeypatch, tmp_path):
    monkeypatch.delenv("SCRIBER_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")

    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        preflight = await client.options(
            "/api/health",
            headers={
                "Origin": "http://tauri.localhost",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Private-Network": "true",
            },
        )
        assert preflight.status == 204
        assert preflight.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
        assert preflight.headers["Access-Control-Allow-Private-Network"] == "true"

        response = await client.get("/api/health", headers={"Origin": "http://tauri.localhost"})
        assert response.status == 200
        assert response.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
        assert response.headers["Access-Control-Allow-Credentials"] == "true"
    finally:
        await client.close()
        ctl.shutdown()


@pytest.mark.asyncio
async def test_youtube_thumbnail_proxy_enforces_allowlist_image_type_and_redirects(monkeypatch):
    monkeypatch.delenv("SCRIBER_ALLOWED_ORIGINS", raising=False)
    fake_session = _FakeThumbnailSession(
        [
            _FakeThumbnailResponse(
                content_type="image/jpeg; charset=binary",
                body=b"\xff\xd8\xff\xe0full",
                chunk_size=2,
            ),
            _FakeThumbnailResponse(content_type="text/html", body=b"<html>"),
            _FakeThumbnailResponse(status=302, location="http://127.0.0.1/private"),
        ]
    )
    app = web.Application(middlewares=[web_api.cors_middleware])
    app[youtube_routes.APP_HTTP_SESSION] = fake_session
    youtube_routes.register_youtube_routes(app, controller=types.SimpleNamespace())
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get(
            "/api/youtube/thumbnail",
            params={"url": "https://i.ytimg.com/vi/abc123/hqdefault.jpg"},
            headers={"Origin": "http://tauri.localhost"},
        )
        assert response.status == 200
        assert response.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
        assert response.headers["Cache-Control"] == "public, max-age=86400"
        assert response.headers["Content-Type"].startswith("image/jpeg")
        assert await response.read() == b"\xff\xd8\xff\xe0full"
        assert fake_session.urls == ["https://i.ytimg.com/vi/abc123/hqdefault.jpg"]

        unsafe = await client.get(
            "/api/youtube/thumbnail",
            params={"url": "https://evil.example/vi/abc123/hqdefault.jpg"},
        )
        assert unsafe.status == 400
        assert len(fake_session.urls) == 1

        non_image = await client.get(
            "/api/youtube/thumbnail",
            params={"url": "https://img.youtube.com/vi/abc123/mqdefault.jpg"},
        )
        assert non_image.status == 415
        assert fake_session.urls[-1] == "https://img.youtube.com/vi/abc123/mqdefault.jpg"

        redirected = await client.get(
            "/api/youtube/thumbnail",
            params={"url": "https://i.ytimg.com/vi/abc123/hqdefault.jpg"},
        )
        assert redirected.status == 502
        assert fake_session.urls[-1] == "https://i.ytimg.com/vi/abc123/hqdefault.jpg"
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_tauri_origin_can_post_frontend_ready(monkeypatch, tmp_path):
    monkeypatch.delenv("SCRIBER_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("SCRIBER_SESSION_TOKEN", "secret")
    monkeypatch.setenv("SCRIBER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SCRIBER_DISABLE_DEVICE_MONITOR", "1")

    ctl = ScriberWebController(asyncio.get_running_loop())
    app = web_api.create_app(ctl)
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        response = await client.post(
            "/api/runtime/frontend-ready?scriberToken=secret",
            headers={"Origin": "http://tauri.localhost"},
            json={
                "apiVersion": "1",
                "tauriRuntime": True,
                "backendBaseUrl": "http://127.0.0.1:8765",
                "locationOrigin": "http://tauri.localhost",
                "path": "/",
            },
        )
        assert response.status == 200
        assert response.headers["Access-Control-Allow-Origin"] == "http://tauri.localhost"
        payload = await response.json()
        assert payload["ready"] is True
        assert payload["lastSeen"]["tauriRuntime"] is True
    finally:
        await client.close()
        ctl.shutdown()


def test_frontend_file_for_request_blocks_path_traversal(tmp_path):
    root = tmp_path / "public"
    root.mkdir()
    (root / "index.html").write_text("index", encoding="utf-8")

    assert web_api._frontend_file_for_request(root, "/../secret.txt") is None
    assert web_api._frontend_file_for_request(root, "/nested/route") == root / "index.html"


def test_frozen_backend_frontend_candidates_require_explicit_env(monkeypatch, tmp_path):
    frontend = tmp_path / "frontend"
    frontend.mkdir()

    monkeypatch.delenv("SCRIBER_FRONTEND_DIST_DIR", raising=False)
    monkeypatch.setattr(web_api, "is_frozen", lambda: True)
    assert web_api._frontend_dist_candidates() == []

    monkeypatch.setenv("SCRIBER_FRONTEND_DIST_DIR", str(frontend))
    assert web_api._frontend_dist_candidates() == [frontend.resolve()]


def test_build_file_upload_limits_uses_provider_metadata(monkeypatch):
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_BYTES", raising=False)
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_MB", raising=False)
    limits = web_api._build_file_upload_limits("mistral")
    assert limits["provider"] == "mistral"
    assert limits["audioMaxLabel"] == "512MB"
    assert limits["providerLabel"] == "Mistral (Segmented)"


def test_build_file_upload_limits_uses_smallest_compression_threshold(monkeypatch):
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_BYTES", raising=False)
    monkeypatch.delenv("SCRIBER_UPLOAD_MAX_MB", raising=False)
    limits = web_api._build_file_upload_limits("smallest")
    assert limits["provider"] == "smallest"
    assert limits["audioMaxLabel"] == "25MB"
    assert limits["compressionThresholdLabel"] == "25MB"


def test_validate_default_stt_service_accepts_known():
    assert web_api._validate_default_stt_service(" OpenAI ") == "openai"


def test_validate_default_stt_service_rejects_unknown():
    with pytest.raises(ValueError):
        web_api._validate_default_stt_service("not-a-provider")


def test_validate_default_stt_service_rejects_removed_aws_provider():
    with pytest.raises(ValueError):
        web_api._validate_default_stt_service("aws")


def test_validate_summarization_model_accepts_known_prefixes():
    assert web_api._validate_summarization_model("gemini-flash-latest") == "gemini-flash-latest"
    assert web_api._validate_summarization_model("gemini-3.5-flash") == "gemini-3.5-flash"
    assert web_api._validate_summarization_model("gemini-3.1-pro-preview") == "gemini-3.1-pro-preview"
    assert web_api._validate_summarization_model("gpt-5.5") == "gpt-5.5"
    assert web_api._validate_summarization_model("gpt-5.4-mini") == "gpt-5.4-mini"
    assert web_api._validate_summarization_model("gpt-5.4-nano") == "gpt-5.4-nano"
    assert web_api._validate_summarization_model("gpt-5-mini") == "gpt-5-mini"
    assert (
        web_api._validate_summarization_model("google/gemini-2.5-flash-lite:nitro")
        == "google/gemini-2.5-flash-lite:nitro"
    )
    assert web_api._validate_summarization_model("openai/gpt-oss-120b") == "openai/gpt-oss-120b"
    assert web_api._validate_summarization_model("openai/gpt-oss-120b:cerebras") == "openai/gpt-oss-120b:cerebras"
    assert web_api._validate_summarization_model("cerebras/gemma-4-31b") == "cerebras/gemma-4-31b"
    assert web_api._validate_summarization_model("celeris-1") == "celeris-1"


def test_validate_summarization_model_accepts_canonical_custom_openrouter_slug():
    assert web_api._validate_summarization_model(" acme-labs/summary_model-v2 ") == "acme-labs/summary_model-v2"


@pytest.mark.parametrize(
    "model",
    [
        "https://openrouter.ai/acme/model",
        "acme/model/extra",
        "acme/model:free",
        "acme/model;secret",
    ],
)
def test_validate_summarization_model_rejects_noncanonical_custom_openrouter_slug(model):
    with pytest.raises(ValueError, match="canonical author/model"):
        web_api._validate_summarization_model(model)


def test_validate_summarization_model_rejects_invalid_prefix():
    with pytest.raises(ValueError):
        web_api._validate_summarization_model("claude-3-opus")
    with pytest.raises(ValueError):
        web_api._validate_summarization_model("celeris-future")


def test_validate_summarization_model_rejects_invalid_chars():
    with pytest.raises(ValueError):
        web_api._validate_summarization_model("gpt-5-mini;rm")


def test_file_transcript_public_payload_never_exposes_owned_local_path(tmp_path):
    source = tmp_path / "private" / "meeting.wav"
    record = web_api.TranscriptRecord(
        id="private-file",
        title="meeting.wav",
        date="Today",
        duration="00:01",
        status="processing",
        type="file",
        language="auto",
        source_url=str(source),
    )

    payload = record.to_public(include_content=True)

    assert record.source_url == str(source)
    assert payload["sourceUrl"] == ""
    assert str(tmp_path) not in str(payload)
