from __future__ import annotations

import asyncio
import time

import pytest
from aiohttp import web

from src.runtime import provider_http
from src.runtime.provider_http import ProviderHttpTransport


async def _start_server() -> tuple[web.AppRunner, str]:
    app = web.Application()

    async def ok(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app.router.add_post("/private/path", ok)
    app.router.add_delete("/private/path", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    sockets = site._server.sockets  # type: ignore[union-attr]
    port = int(sockets[0].getsockname()[1])
    return runner, f"http://127.0.0.1:{port}/private/path?ignored=yes"


@pytest.mark.asyncio
async def test_provider_http_reuses_connection_and_redacts_url() -> None:
    runner, url = await _start_server()
    transport = ProviderHttpTransport()
    try:
        session = await transport.session()
        trace_context = transport.trace_request_context(provider="azure_mai")
        for _ in range(2):
            async with session.post(
                url,
                data=b"fixture-audio-must-not-appear",
                trace_request_ctx=trace_context,
            ) as response:
                assert await response.json() == {"ok": True}

        diagnostics = transport.diagnostics()
        assert diagnostics["connectionCreatedCount"] == 1
        assert diagnostics["connectionReusedCount"] == 1
        assert diagnostics["retainedRequestCount"] == 2
        assert all(item["provider"] == "azure_mai" for item in diagnostics["items"])
        rendered = str(diagnostics)
        assert "private/path" not in rendered
        assert "ignored=yes" not in rendered
        assert "fixture-audio" not in rendered
    finally:
        await transport.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_provider_http_emits_request_chunk_markers() -> None:
    runner, url = await _start_server()
    transport = ProviderHttpTransport()
    markers: list[tuple[str, int | None]] = []

    def mark(name: str, *, timestamp_ns: int | None = None) -> None:
        markers.append((name, timestamp_ns))

    try:
        session = await transport.session()
        async with session.post(
            url,
            data=b"bounded-fixture",
            trace_request_ctx=transport.trace_request_context(
                provider="test",
                marker=mark,
            ),
        ) as response:
            await response.read()

        names = [name for name, _timestamp in markers]
        assert names[0] == "request_started"
        assert "first_request_chunk_sent" in names
        assert "last_request_chunk_sent" in names
        assert "response_headers_received" in names
        assert names[-1] == "first_response_chunk_received"
        assert all(timestamp is not None and timestamp > 0 for _name, timestamp in markers)
    finally:
        await transport.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_provider_http_session_view_attaches_context_implicitly() -> None:
    runner, url = await _start_server()
    transport = ProviderHttpTransport()
    markers: list[str] = []
    try:
        session = await transport.session_view(
            provider="openai_async",
            marker=lambda name, **_kwargs: markers.append(name),
        )
        async with session.post(url, data=b"fixture") as response:
            await response.read()
        assert markers == [
            "request_started",
            "first_request_chunk_sent",
            "last_request_chunk_sent",
            "response_headers_received",
            "first_response_chunk_received",
        ]
        item = transport.diagnostics()["items"][0]
        assert item["provider"] == "openai_async"
        assert item["outcome"] == "response_body"
        assert item["responseChunkCount"] >= 1
    finally:
        await transport.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("generic_request", [False, True])
async def test_remote_deletion_keeps_transport_diagnostics_without_reopening_provider_request(generic_request) -> None:
    runner, url = await _start_server()
    transport = ProviderHttpTransport()
    markers: list[str] = []
    try:
        view = await transport.session_view(
            provider="speechmatics_async", marker=lambda name, **_kwargs: markers.append(name)
        )
        request = view.request("DELETE", url) if generic_request else view.delete(url)
        async with request as response:
            assert await response.json() == {"ok": True}
        assert markers == []
        diagnostics = transport.diagnostics()
        assert diagnostics["items"][0]["provider"] == "speechmatics_async"
        assert diagnostics["items"][0]["outcome"] == "response_body"
        assert "private/path" not in str(diagnostics)
    finally:
        await transport.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_provider_http_close_is_idempotent() -> None:
    transport = ProviderHttpTransport()
    session = await transport.session()
    assert transport.is_open
    assert await transport.close() is True
    assert await transport.close() is True
    assert session.closed
    assert not transport.is_open


@pytest.mark.asyncio
async def test_provider_http_close_seals_new_work_but_defers_for_active_route() -> None:
    transport = ProviderHttpTransport()

    async with transport.borrow() as route:
        primary = await route.session_view(provider="cerebras")
        session = primary._session

        assert await transport.close() is False
        diagnostics = transport.diagnostics()
        assert diagnostics["closeRequested"] is True
        assert diagnostics["activeBorrowCount"] == 1
        assert not session.closed

        with pytest.raises(RuntimeError, match="rejects new work"):
            await transport.session_view(provider="unowned")
        with pytest.raises(RuntimeError, match="rejects new work"):
            async with transport.borrow():
                pass

        fallback = await route.session_view(provider="openrouter")
        assert fallback._session is session
        assert not session.closed

    assert session.closed
    assert not transport.is_open
    assert transport.diagnostics()["activeBorrowCount"] == 0
    with pytest.raises(RuntimeError, match="rejects new work"):
        await transport.session()


@pytest.mark.asyncio
async def test_provider_http_last_parallel_borrow_owns_deferred_close() -> None:
    transport = ProviderHttpTransport()

    async with transport.borrow() as first:
        session = (await first.session_view(provider="first"))._session
        async with transport.borrow() as second:
            assert (await second.session_view(provider="second"))._session is session
            assert await transport.close() is False
        assert not session.closed
        assert transport.diagnostics()["activeBorrowCount"] == 1

    assert session.closed
    assert transport.diagnostics()["activeBorrowCount"] == 0


@pytest.mark.asyncio
async def test_provider_http_deferred_close_survives_repeated_cancellation() -> None:
    transport = ProviderHttpTransport()
    close_started = asyncio.Event()
    allow_close = asyncio.Event()
    release_route = asyncio.Event()
    route_ready = asyncio.Event()

    class _SlowSession:
        closed = False

        async def close(self) -> None:
            close_started.set()
            await allow_close.wait()
            self.closed = True

    slow_session = _SlowSession()
    transport._loop = asyncio.get_running_loop()
    transport._session = slow_session  # type: ignore[assignment]

    async def use_route() -> None:
        async with transport.borrow() as route:
            await route.session_view(provider="openrouter")
            route_ready.set()
            await release_route.wait()

    task = asyncio.create_task(use_route())
    await route_ready.wait()
    assert await transport.close() is False
    release_route.set()
    await close_started.wait()
    task.cancel()
    task.cancel()
    allow_close.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert slow_session.closed
    assert not transport.is_open


@pytest.mark.asyncio
async def test_loop_teardown_still_closes_the_pool_during_a_late_delete() -> None:
    async def finish_recording():
        transport = ProviderHttpTransport()
        session = await transport.session()
        async with transport.borrow():
            assert not await transport.close()
            transport.retain_delete(asyncio.create_task(asyncio.sleep(60)))
        # Exiting asyncio.run cancels the stalled delete and its deferred close.
        return session

    session = await asyncio.to_thread(asyncio.run, finish_recording())
    assert session.closed


@pytest.mark.asyncio
async def test_provider_http_close_before_first_session_permanently_seals_transport() -> None:
    transport = ProviderHttpTransport()

    assert await transport.close() is True
    assert transport.diagnostics()["closeRequested"] is True
    with pytest.raises(RuntimeError, match="rejects new work"):
        await transport.session()
    with pytest.raises(RuntimeError, match="rejects new work"):
        async with transport.borrow():
            pass


@pytest.mark.asyncio
async def test_provider_http_never_returns_session_from_another_loop() -> None:
    transport = ProviderHttpTransport()
    await transport.session()

    async def reject() -> None:
        with pytest.raises(RuntimeError, match="cannot cross asyncio event loops"):
            await transport.session()

    try:
        await asyncio.to_thread(asyncio.run, reject())
    finally:
        await transport.close()


async def _post_after_recording(monkeypatch, *, keep_warm: bool) -> tuple[ProviderHttpTransport, list[str]]:
    """Record for longer than the keep-alive, then send the audio request."""
    monkeypatch.setattr(provider_http, "_keepalive_seconds_setting", lambda: 0.4)
    runner, url = await _start_server()
    transport = ProviderHttpTransport()
    recording = asyncio.get_running_loop().create_future()

    async def prewarm(target: str, *, provider: str, min_interval_seconds: float = 30.0) -> bool:
        # The production method accepts HTTPS only. Use the same pool locally.
        del min_interval_seconds
        transport._prewarmed_origins[target] = time.monotonic()
        async with (await transport.session_view(provider=f"{provider}_prewarm")).options(target) as response:
            await response.read()
        return True

    monkeypatch.setattr(transport, "prewarm_origin", prewarm)
    try:
        await prewarm(url, provider="azure_mai")
        keeper = (
            asyncio.create_task(
                transport.keep_origins_warm([(url, "azure_mai")], until=recording, active=lambda: not recording.done())
            )
            if keep_warm
            else None
        )
        # One expired period is enough to show that the pool drops an idle socket.
        await asyncio.sleep(1.2 if keep_warm else 0.6)
        recording.set_result(None)
        if keeper is not None:
            await asyncio.wait_for(keeper, 5.0)
        async with (await transport.session_view(provider="azure_mai")).post(url, data=b"audio") as response:
            assert response.status == 200
        return transport, [
            item["connection"] for item in transport.diagnostics()["items"] if item["provider"] == "azure_mai"
        ]
    finally:
        await transport.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize(("keep_warm", "connection"), [(False, "created"), (True, "reused")])
async def test_audio_request_reuses_the_prewarmed_socket_after_a_long_recording(
    monkeypatch, keep_warm: bool, connection: str
) -> None:
    transport, connections = await _post_after_recording(monkeypatch, keep_warm=keep_warm)
    assert connections == [connection]
    if keep_warm:
        assert transport.diagnostics()["connectionCreatedCount"] == 1


@pytest.mark.asyncio
async def test_keep_warm_counts_from_the_last_prewarm_and_stops_with_the_recording(monkeypatch) -> None:
    monkeypatch.setattr(provider_http, "_keepalive_seconds_setting", lambda: 60.0)
    transport = ProviderHttpTransport()
    recording = asyncio.get_running_loop().create_future()
    state = {"active": True}
    renewed: list[str] = []
    waits: list[float] = []

    async def prewarm(url: str, *, provider: str, min_interval_seconds: float) -> bool:
        assert min_interval_seconds == 0.0
        renewed.append(provider)
        if provider == "openrouter":
            transport._prewarmed_origins.pop(url, None)
            return False
        transport._prewarmed_origins[url] = time.monotonic()
        return True

    async def wait(futures, *, timeout):
        waits.append(timeout)
        state["active"] = len(waits) < 3
        return set(), set(futures)

    monkeypatch.setattr(transport, "prewarm_origin", prewarm)
    monkeypatch.setattr(provider_http.asyncio, "wait", wait)
    # The start skipped its own prewarm because the previous dictation was recent.
    transport._prewarmed_origins["https://stt.test"] = time.monotonic() - 25
    await transport.keep_origins_warm(
        [("https://stt.test", "azure_mai"), ("https://polish.test", "openrouter")],
        until=recording,
        active=lambda: state["active"],
    )

    assert waits[0] == pytest.approx(20, abs=1)
    # A failed renewal waits a full interval as well instead of retrying at once.
    assert waits[1:] == [pytest.approx(45, abs=1)] * 2
    assert renewed == ["azure_mai", "openrouter"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("api_key", "expected"), [("", ("OPTIONS", None)), ("secret", ("GET", "Bearer secret"))])
async def test_prewarm_sends_a_key_only_when_the_caller_passes_one(monkeypatch, api_key: str, expected: tuple) -> None:
    transport = ProviderHttpTransport()
    session = await transport.session()
    sent = []

    def request(method, url, **kwargs):
        sent.append((method, (kwargs["headers"] or {}).get("Authorization")))
        assert kwargs["allow_redirects"] is False
        raise OSError("offline")

    monkeypatch.setattr(session, "request", request)
    try:
        assert await transport.prewarm_origin("https://provider.test/key", provider="p", api_key=api_key) is False
    finally:
        await transport.close()
    assert sent == [expected]
    assert "secret" not in str(transport.diagnostics())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "sent_url"),
    [
        ("https://user:secret@provider.test/v2/jobs", None),
        ("https://provider.test/v2/jobs?token=secret#secret", "https://provider.test/v2/jobs"),
    ],
)
async def test_prewarm_never_sends_what_a_configured_address_contains(monkeypatch, url, sent_url) -> None:
    transport = ProviderHttpTransport()
    session = await transport.session()
    sent = []

    def request(_method, target, **_kwargs):
        sent.append(target)
        raise OSError("offline")

    monkeypatch.setattr(session, "request", request)
    try:
        assert await transport.prewarm_origin(url, provider="p") is False
    finally:
        await transport.close()
    assert sent == ([sent_url] if sent_url else [])
