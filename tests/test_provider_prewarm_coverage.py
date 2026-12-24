"""Regression tests for live dictation HTTP/TLS prewarm coverage and OpenAI pool reuse."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src import summarization_providers
from src.config import Config
from src.web_api import ScriberWebController


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "soniox_mode", "soniox_region", "expected_url", "expected_label"),
    [
        ("soniox", "async", "us", "https://api.soniox.com/v1/files", "soniox_async"),
        ("soniox", "async", "eu", "https://api.eu.soniox.com/v1/files", "soniox_async"),
        ("soniox_async", "realtime", "eu", "https://api.eu.soniox.com/v1/files", "soniox_async"),
        ("mistral", "realtime", "us", "https://api.mistral.ai/v1/audio/transcriptions", "mistral"),
        ("mistral_async", "realtime", "us", "https://api.mistral.ai/v1/audio/transcriptions", "mistral_async"),
        ("assemblyai", "realtime", "us", "https://api.assemblyai.com/v2/upload", "assemblyai"),
        ("gemini_stt", "realtime", "us", "https://generativelanguage.googleapis.com/", "gemini_stt"),
        ("gladia_async", "realtime", "us", "https://api.gladia.io/v2/upload", "gladia_async"),
        ("smallest_async", "realtime", "us", "https://api.smallest.ai/waves/v1/pulse/get_text", "smallest_async"),
        (
            "modulate_async",
            "realtime",
            "us",
            "https://modulate-developer-apis.com/api/velma-2-stt-batch",
            "modulate_async",
        ),
        ("meta_stt_async", "realtime", "us", "https://api.meta.ai/v1/asr/transcribe", "meta_stt_async"),
    ],
)
async def test_schedule_live_provider_tls_prewarm_covers_all_http_stt_providers(
    monkeypatch,
    provider: str,
    soniox_mode: str,
    soniox_region: str,
    expected_url: str,
    expected_label: str,
):
    monkeypatch.setattr(Config, "SONIOX_MODE", soniox_mode)
    monkeypatch.setattr(Config, "SONIOX_REGION", soniox_region)
    monkeypatch.setattr(Config, "POST_PROCESSING_ENGINE", "cloud")

    prewarm = AsyncMock(return_value=True)
    pending = []
    controller = SimpleNamespace(
        _shutting_down=False,
        _loop=asyncio.get_running_loop(),
        _provider_http_transport=SimpleNamespace(prewarm_origin=prewarm),
        _spawn_detached=lambda coro, *, name: pending.append(coro),
    )

    ScriberWebController._schedule_live_provider_tls_prewarm(controller, provider, post_process=False)
    await asyncio.gather(*pending)
    prewarm.assert_awaited_once_with(expected_url, provider=expected_label)


@pytest.mark.asyncio
async def test_schedule_live_provider_tls_prewarm_covers_meta_polishing_and_skips_soniox_realtime(monkeypatch):
    monkeypatch.setattr(Config, "SONIOX_MODE", "realtime")
    monkeypatch.setattr(Config, "POST_PROCESSING_ENGINE", "cloud")
    monkeypatch.setattr(Config, "POST_PROCESSING_MODEL", "muse-spark-1.3")

    prewarm = AsyncMock(return_value=True)
    pending = []
    controller = SimpleNamespace(
        _shutting_down=False,
        _loop=asyncio.get_running_loop(),
        _provider_http_transport=SimpleNamespace(prewarm_origin=prewarm),
        _spawn_detached=lambda coro, *, name: pending.append(coro),
    )

    ScriberWebController._schedule_live_provider_tls_prewarm(controller, "soniox", post_process=True)
    await asyncio.gather(*pending)
    prewarm.assert_awaited_once_with("https://api.meta.ai/v1/chat/completions", provider="meta")


@pytest.mark.asyncio
async def test_openai_shared_http_client_reuses_pool_warms_without_auth_and_closes_cleanly(monkeypatch):
    await summarization_providers.close_shared_openai_http_client()
    openai_mod = summarization_providers._load_openai_sdk()
    client_a = summarization_providers._shared_openai_http_client(openai_mod)
    client_b = summarization_providers._shared_openai_http_client(openai_mod)
    assert client_a is not None
    assert client_a is client_b
    # A warm socket has to outlast the dictation it was opened for.
    assert client_a._transport._pool._keepalive_expiry >= 60

    calls: list[tuple[str, dict]] = []

    async def fake_options(url: str, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=204)

    monkeypatch.setattr(client_a, "options", fake_options)
    assert await summarization_providers.prewarm_openai_http_origin(min_interval_seconds=30.0) is True
    # Rate-limited inside min_interval_seconds
    assert await summarization_providers.prewarm_openai_http_origin(min_interval_seconds=30.0) is False
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == "https://api.openai.com/v1/responses"
    assert kwargs["follow_redirects"] is False
    assert "headers" not in kwargs

    # The shared pool keeps no cookies that a later unauthenticated request would send.
    answer = httpx.Response(204, headers={"Set-Cookie": "sample=test"}, request=httpx.Request("OPTIONS", url))
    client_a.cookies.extract_cookies(answer)
    assert "cookie" not in client_a.build_request("OPTIONS", url).headers

    await summarization_providers.close_shared_openai_http_client()
    assert getattr(client_a, "is_closed", False) is True


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("", "https://api.openai.com/v1/responses"),
        ("https://gateway.test/openai/secret?key=secret", "https://gateway.test/"),
        ("https://user:secret@gateway.test/v1", None),
        ("http://127.0.0.1:8080/v1", None),
    ],
)
def test_openai_prewarm_follows_the_configured_address_without_its_secrets(monkeypatch, configured, expected):
    monkeypatch.setenv("OPENAI_BASE_URL", configured)
    assert summarization_providers._openai_prewarm_url() == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("", ["https://asr.api.speechmatics.com/"]),
        ("https://speech.test/secret?key=secret", ["https://speech.test/"]),
        ("https://user:secret@speech.test/v2", []),
    ],
)
async def test_speechmatics_prewarm_uses_only_the_host(monkeypatch, configured, expected):
    monkeypatch.setenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL", configured)
    pending = []
    prewarm = AsyncMock()
    controller = SimpleNamespace(
        _shutting_down=False,
        _loop=asyncio.get_running_loop(),
        _provider_http_transport=SimpleNamespace(prewarm_origin=prewarm),
        _spawn_detached=lambda coro, **_kwargs: pending.append(coro),
    )
    ScriberWebController._schedule_live_provider_tls_prewarm(controller, "speechmatics_async", post_process=False)
    await asyncio.gather(*pending)
    assert [call.args[0] for call in prewarm.await_args_list] == expected
