"""Read streamed text generations into the shape of their unstreamed response.

Callers keep one set of checks for finish reasons, usage and content. The text
received so far is only a preview and must never be stored.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, Callable
from typing import Any

import aiohttp

from src.runtime.http_response import ResponseTooLargeError

_READ_BYTES = 64 * 1024
_END_OF_BODY_SECONDS = 0.25
_DONE: dict[str, Any] = {}


def is_event_stream(response: Any) -> bool:
    """A server may ignore the request to stream and answer with plain JSON."""
    return getattr(response, "content_type", "") == "text/event-stream"


async def _events(response: Any, max_bytes: int) -> AsyncGenerator[dict[str, Any]]:
    received = 0
    pending = b""
    async for chunk in response.content.iter_chunked(_READ_BYTES):
        received += len(chunk)
        if received > max_bytes:
            raise ResponseTooLargeError(f"HTTP response exceeds {max_bytes} bytes")
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
            if (event := _event(line)) is not None:
                yield event
    if (event := _event(pending)) is not None:
        yield event


def _event(line: bytes) -> dict[str, Any] | None:
    # Both APIs put one JSON object on one line. Comments keep the connection open.
    if not line.startswith(b"data:"):
        return None
    data = line[5:].strip()
    if not data:
        return None
    if data == b"[DONE]":
        return _DONE
    event = json.loads(data)
    if not isinstance(event, dict):
        raise json.JSONDecodeError("Stream event is not an object", "", 0)
    return event


async def read_chat_completion_stream(
    response: Any, *, max_bytes: int, on_text: Callable[[str], None]
) -> dict[str, Any]:
    """Collect OpenAI-compatible chunks. Scriber always requests one choice.

    Only a finish reason proves that the text is complete. ``[DONE]`` merely
    ends the stream.
    """
    result: dict[str, Any] = {}
    choice: dict[str, Any] = {}
    text = ""
    done = failed = False
    try:
        async with contextlib.aclosing(_events(response, max_bytes)) as events:
            async for event in events:
                if event is _DONE:
                    done = True
                    break
                result |= {key: event[key] for key in ("id", "model", "provider", "usage") if event.get(key)}
                if event.get("error"):
                    # The status was already sent. Nothing that follows makes up for it.
                    failed = True
                    continue
                choices = event.get("choices")
                part = choices[0] if isinstance(choices, list) and choices else None
                if not isinstance(part, dict):
                    continue
                choice |= {
                    key: part[key] for key in ("finish_reason", "native_finish_reason", "error") if part.get(key)
                }
                delta = part.get("delta")
                addition = delta.get("content") if isinstance(delta, dict) else None
                if isinstance(addition, str) and addition:
                    text += addition
                    on_text(text)
    except aiohttp.ClientError, TimeoutError:
        # A finished answer was paid for. Do not request it again.
        if not failed and not choice:
            raise
    if done:
        # Reading to the end lets the pool keep the connection.
        with contextlib.suppress(aiohttp.ClientError, TimeoutError):
            async with asyncio.timeout(_END_OF_BODY_SECONDS):
                async for _ in response.content.iter_chunked(_READ_BYTES):
                    pass
    elif not failed and not choice:
        raise aiohttp.ClientPayloadError("The generation stream ended early")
    if failed or not choice.get("finish_reason"):
        # Callers treat this like a stopped generation and never store the text.
        choice["finish_reason"] = "error"
    return {**result, "choices": [{**choice, "message": {"role": "assistant", "content": text}}]}


async def read_gemini_stream(response: Any, *, max_bytes: int, on_text: Callable[[str], None]) -> dict[str, Any]:
    """Collect ``streamGenerateContent`` chunks into one ``generateContent`` response."""
    result: dict[str, Any] = {}
    candidate: dict[str, Any] = {}
    text = ""
    async for event in _events(response, max_bytes):
        result |= {key: event[key] for key in ("usageMetadata", "promptFeedback") if event.get(key)}
        candidates = event.get("candidates")
        part = candidates[0] if isinstance(candidates, list) and candidates else None
        if not isinstance(part, dict):
            continue
        if part.get("finishReason"):
            candidate["finishReason"] = part["finishReason"]
        content = part.get("content")
        pieces = content.get("parts") if isinstance(content, dict) else None
        addition = "".join(
            piece["text"] for piece in pieces or () if isinstance(piece, dict) and isinstance(piece.get("text"), str)
        )
        if addition:
            text += addition
            on_text(text)
    if not candidate and (text or not result.get("promptFeedback")):
        raise aiohttp.ClientPayloadError("The generation stream ended early")
    return {**result, "candidates": [{**candidate, "content": {"parts": [{"text": text}]}}]}
