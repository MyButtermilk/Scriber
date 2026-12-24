from __future__ import annotations

import asyncio
import contextvars
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from src import summarization, summarization_providers
from src.runtime.generation_stream import read_chat_completion_stream, read_gemini_stream
from src.runtime.http_response import ResponseTooLargeError


def _sse(*events, end="data: [DONE]\n\n") -> bytes:
    return ("".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events) + end).encode()


def _delta(text, **choice):
    return {"id": "gen-1", "model": "author/model", "choices": [{"index": 0, "delta": {"content": text}, **choice}]}


async def _collect(reader, *bodies: bytes, max_bytes=1 << 20):
    async def handler(request):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for body in bodies:
            await response.write(body)
        return response

    app = web.Application()
    app.router.add_get("/", handler)
    shown: list[str] = []
    async with TestServer(app) as server, aiohttp.ClientSession() as session, session.get(server.make_url("/")) as resp:
        return await reader(resp, max_bytes=max_bytes, on_text=shown.append), shown


@pytest.mark.asyncio
async def test_chat_stream_matches_the_unstreamed_response_shape():
    body = b": OPENROUTER PROCESSING\n\n" + _sse(
        _delta(""),
        _delta("<h2>Übersicht"),
        _delta("</h2>", finish_reason="stop", native_finish_reason="STOP"),
        {"id": "gen-1", "choices": [], "usage": {"completion_tokens": 7}},
    )
    # The network may split a character or a line anywhere.
    split = body.index("Ü".encode()) + 1
    data, shown = await _collect(read_chat_completion_stream, body[:split], body[split:])

    assert data == {
        "id": "gen-1",
        "model": "author/model",
        "usage": {"completion_tokens": 7},
        "choices": [
            {
                "finish_reason": "stop",
                "native_finish_reason": "STOP",
                "message": {"role": "assistant", "content": "<h2>Übersicht</h2>"},
            }
        ],
    }
    assert shown == ["<h2>Übersicht", "<h2>Übersicht</h2>"]


@pytest.mark.asyncio
async def test_chat_stream_failures_never_look_complete():
    with pytest.raises(aiohttp.ClientPayloadError):
        await _collect(read_chat_completion_stream, _sse(_delta("<h2>Half"), end=""))
    with pytest.raises(json.JSONDecodeError):
        await _collect(read_chat_completion_stream, b"data: {broken\n\n")
    with pytest.raises(ResponseTooLargeError):
        await _collect(read_chat_completion_stream, _sse(_delta("x" * 5000)), max_bytes=1000)

    data, _ = await _collect(
        read_chat_completion_stream, _sse(_delta("<h2>Half"), {"error": {"code": 502, "message": "upstream"}})
    )
    assert summarization_providers._extract_openrouter_response_text(data) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        [_delta("<h2>Half")],  # [DONE] ends the stream, but proves nothing about the text.
        [_delta("<h2>Half"), {"error": {"code": 502}}, _delta("", finish_reason="stop")],
        [_delta("<h2>Half"), {}],
    ],
    ids=["done-without-reason", "stop-after-error", "empty-event"],
)
async def test_chat_stream_never_stores_an_unconfirmed_text(events):
    data, _ = await _collect(read_chat_completion_stream, _sse(*events))
    assert summarization_providers._extract_openrouter_response_text(data) == ""


@pytest.mark.asyncio
async def test_an_empty_event_does_not_end_a_chat_stream():
    with pytest.raises(aiohttp.ClientPayloadError):
        await _collect(read_chat_completion_stream, _sse(_delta("<h2>Half"), {}, end=""))


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["held open", "reset", "reset before done"])
async def test_a_finished_chat_answer_is_not_requested_again(monkeypatch, ending):
    requests = []
    released = asyncio.Event()

    async def handler(request):
        requests.append(await request.json())
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        end = "" if ending == "reset before done" else "data: [DONE]\n\n"
        await response.write(_sse(_delta(SUMMARY, finish_reason="stop"), end=end))
        if ending == "held open":
            await released.wait()
        else:
            await asyncio.sleep(0.05)
            request.transport.abort()
        return response

    app = web.Application()
    app.router.add_post("/", handler)
    monkeypatch.setattr(
        summarization, "_summary_preview", contextvars.ContextVar("preview", default=lambda _text: None)
    )
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        try:
            data = await asyncio.wait_for(
                summarization_providers._post_chat_completion_json(
                    provider="openrouter", url=str(server.make_url("/")), payload={}, headers={}, session=session
                ),
                5,
            )
        finally:
            released.set()
    assert summarization_providers._extract_openrouter_response_text(data) == SUMMARY
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_a_repeated_request_takes_the_rejected_text_back(monkeypatch):
    shown: list[str] = []

    async def handler(request):
        first = shown == [""]
        body = _sse(_delta("<h2>Half"), end="") if first else _sse(_delta(SUMMARY, finish_reason="stop"))
        return web.Response(body=body, content_type="text/event-stream")

    app = web.Application()
    app.router.add_post("/", handler)
    monkeypatch.setattr(summarization, "_summary_preview", contextvars.ContextVar("preview", default=shown.append))
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        await summarization_providers._post_chat_completion_json(
            provider="openrouter", url=str(server.make_url("/")), payload={}, headers={}, session=session
        )
    assert shown == ["", "<h2>Half", "", SUMMARY]


@pytest.mark.asyncio
async def test_gemini_stream_matches_the_unstreamed_response_shape():
    def chunk(text, **extra):
        return {"candidates": [{"content": {"parts": [{"text": text}]}, **extra}]}

    data, shown = await _collect(
        read_gemini_stream,
        _sse(
            chunk("<h2>A"),
            {**chunk("</h2>", finishReason="STOP"), "usageMetadata": {"candidatesTokenCount": 3, "totalTokenCount": 9}},
            end="",
        ),
    )
    assert summarization_providers._extract_gemini_response(data) == ("<h2>A</h2>", "STOP", 3, 9)
    assert shown[-1] == "<h2>A</h2>"

    blocked, _ = await _collect(read_gemini_stream, _sse({"promptFeedback": {"blockReason": "SAFETY"}}, end=""))
    assert blocked["promptFeedback"] == {"blockReason": "SAFETY"}
    with pytest.raises(aiohttp.ClientPayloadError):
        await _collect(read_gemini_stream, _sse(chunk("<h2>Half"), end=""))
    # Feedback about the request says nothing about the end of the answer.
    with pytest.raises(aiohttp.ClientPayloadError):
        await _collect(read_gemini_stream, _sse(chunk("<h2>Half"), {"promptFeedback": {"safetyRatings": []}}, end=""))


SUMMARY = "<section><h2>Title</h2><p>Standfirst</p></section>"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["stream", "json"])
@pytest.mark.parametrize("model", ["author/model", "gemini-flash-latest"])
async def test_a_previewed_summary_equals_the_unstreamed_one(monkeypatch, model, answer):
    """The preview changes only how the same single request is read."""
    requests: list[tuple[str, bool]] = []
    gemini = model.startswith("gemini")

    async def handler(request):
        body = await request.json()
        requests.append((request.path, body.get("stream", False)))
        if gemini:
            whole = {"candidates": [{"content": {"parts": [{"text": SUMMARY}]}, "finishReason": "STOP"}]}
            parts = [
                {"candidates": [{"content": {"parts": [{"text": text}]}}]} for text in (SUMMARY[:20], SUMMARY[20:])
            ]
            parts.append({"candidates": [{"finishReason": "STOP"}]})
        else:
            whole = {"choices": [{"message": {"content": SUMMARY}, "finish_reason": "stop"}]}
            parts = [_delta(SUMMARY[:20]), _delta(SUMMARY[20:], finish_reason="stop")]
        if answer == "json" or not (body.get("stream") or "stream" in request.path):
            return web.json_response(whole)
        return web.Response(
            body=_sse(*parts, end="" if gemini else "data: [DONE]\n\n"), content_type="text/event-stream"
        )

    app = web.Application()
    app.router.add_post("/{path:.*}", handler)
    async with TestServer(app) as server:
        post = aiohttp.ClientSession.post
        monkeypatch.setattr(
            aiohttp.ClientSession,
            "post",
            lambda self, url, **kwargs: post(self, server.make_url(url.split("/", 3)[3].join(("/", ""))), **kwargs),
        )
        monkeypatch.setattr(summarization.Config, "OPENROUTER_API_KEY", "test", raising=False)
        monkeypatch.setattr(summarization.Config, "GOOGLE_API_KEY", "test", raising=False)

        plain = await summarization.summarize_text("Some words.", model)
        shown: list[str] = []
        with summarization.summary_preview(shown.append):
            previewed = await summarization.summarize_text("Some words.", model)
        await summarization.summarize_text("Some words.", model)

    assert previewed == plain == SUMMARY
    assert shown == (["", SUMMARY[:20], SUMMARY] if answer == "stream" else [""])
    assert len(requests) == 3
    streamed = [stream or "streamGenerateContent" in path for path, stream in requests]
    assert streamed == [False, True, False]
