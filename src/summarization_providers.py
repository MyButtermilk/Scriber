"""LLM provider implementations for transcript summarization and live-mic polishing."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import math
import os
import re
import sys
import time
import weakref
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from http.cookiejar import DefaultCookiePolicy
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from src.core.provider_errors import (
    ProviderTransportError,
    provider_public_code,
    provider_transport_error,
)
from src.runtime.generation_stream import is_event_stream, read_chat_completion_stream, read_gemini_stream
from src.summary_html import normalize_summary_document_html


def _sm() -> Any:
    """Resolve the owning summarization module so test monkeypatches stay honored."""
    return sys.modules["src.summarization"]


@asynccontextmanager
async def _summary_http_session(provider: str) -> AsyncIterator[Any]:
    """Use the Live Mic lease when present. Only standalone requests own a session."""
    timeout_seconds = _sm()._summary_timeout_seconds()
    timeout = aiohttp.ClientTimeout(
        total=timeout_seconds,
        connect=min(15, timeout_seconds),
        sock_connect=min(15, timeout_seconds),
        sock_read=timeout_seconds,
    )
    try:
        transport = _sm()._live_mic_provider_http_transport_override.get()
        if transport is not None:
            view = await transport.session_view(provider=provider)
            yield _sm()._RequestTimeoutSessionView(view, timeout)
            return
        async with aiohttp.ClientSession(timeout=timeout) as session:
            yield session
    except aiohttp.ClientError as exc:
        _sm().logger.error("{} summarization HTTP error ({})", provider, type(exc).__name__)
        raise provider_transport_error(provider, "summarization", code=type(exc).__name__) from None
    except json.JSONDecodeError as exc:
        _sm().logger.error("{} summarization parse error ({})", provider, type(exc).__name__)
        raise provider_transport_error(provider, "summarization_response", code="invalid_json") from None


def _is_meta_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._is_meta_model(*args, **kwargs))


def _is_openrouter_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._is_openrouter_model(*args, **kwargs))


def _cerebras_model_id(*args: Any, **kwargs: Any) -> str:
    return str(_sm()._cerebras_model_id(*args, **kwargs))


def _gemini_thinking_level_for_model(*args: Any, **kwargs: Any) -> str | None:
    return _sm()._gemini_thinking_level_for_model(*args, **kwargs)


def _is_gemini_thinking_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._is_gemini_thinking_model(*args, **kwargs))


def _is_openrouter_reasoning_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._is_openrouter_reasoning_model(*args, **kwargs))


def _is_openrouter_provider_routed_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._is_openrouter_provider_routed_model(*args, **kwargs))


def _openrouter_payload_model(*args: Any, **kwargs: Any) -> str:
    return str(_sm()._openrouter_payload_model(*args, **kwargs))


def _openrouter_provider_order_for_model(*args: Any, **kwargs: Any) -> list[str]:
    return list(_sm()._openrouter_provider_order_for_model(*args, **kwargs))


def _openrouter_provider_allow_fallbacks_for_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._openrouter_provider_allow_fallbacks_for_model(*args, **kwargs))


def _openrouter_model_candidates(*args: Any, **kwargs: Any) -> list[str]:
    return list(_sm()._openrouter_model_candidates(*args, **kwargs))


def _openrouter_fallback_models(*args: Any, **kwargs: Any) -> list[str]:
    return list(_sm()._openrouter_fallback_models(*args, **kwargs))


def _openrouter_nitro_model(*args: Any, **kwargs: Any) -> str:
    return str(_sm()._openrouter_nitro_model(*args, **kwargs))


def _openrouter_model_family(*args: Any, **kwargs: Any) -> str:
    return str(_sm()._openrouter_model_family(*args, **kwargs))


def _same_openrouter_model(*args: Any, **kwargs: Any) -> bool:
    return bool(_sm()._same_openrouter_model(*args, **kwargs))


def _env_int(*args: Any, **kwargs: Any) -> int:
    return int(_sm()._env_int(*args, **kwargs))


def _env_float(*args: Any, **kwargs: Any) -> float:
    return float(_sm()._env_float(*args, **kwargs))


_OPENAI_HTTP_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Any] = weakref.WeakKeyDictionary()
_OPENAI_PREWARM_LAST_AT: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, float] = weakref.WeakKeyDictionary()
_OPENAI_PREWARM_URL = "https://api.openai.com/v1/responses"
_OPENAI_KEEPALIVE_SECONDS = 120.0


def _load_openai_sdk() -> Any:
    """Import the SDK and its lazily loaded Responses module, which takes seconds."""
    import openai

    with contextlib.suppress(ImportError):
        importlib.import_module("openai.resources.responses")
    return openai


def _is_real_openai_sdk(openai_mod: Any) -> bool:
    async_cls = getattr(openai_mod, "AsyncOpenAI", None)
    module_name = str(getattr(async_cls, "__module__", ""))
    return bool(
        isinstance(async_cls, type)
        and (module_name == "openai" or module_name.startswith("openai."))
        and callable(getattr(openai_mod, "DefaultAsyncHttpxClient", None))
    )


def _shared_openai_http_client(openai_mod: Any) -> Any | None:
    """Return one loop-bound httpx pool for real OpenAI SDK requests."""
    if not _is_real_openai_sdk(openai_mod):
        return None
    loop = asyncio.get_running_loop()
    client = _OPENAI_HTTP_CLIENTS.get(loop)
    if client is not None and not getattr(client, "is_closed", False):
        return client
    # The SDK drops an idle connection after five seconds, before most dictations end.
    defaults = openai_mod.DEFAULT_CONNECTION_LIMITS
    limits = type(defaults)(
        max_connections=defaults.max_connections,
        max_keepalive_connections=defaults.max_keepalive_connections,
        keepalive_expiry=_OPENAI_KEEPALIVE_SECONDS,
    )
    client = openai_mod.DefaultAsyncHttpxClient(limits=limits)
    # The pool is shared, also with the unauthenticated prewarm. Keep no cookies.
    client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=()))
    _OPENAI_HTTP_CLIENTS[loop] = client
    return client


def _openai_prewarm_url() -> str | None:
    """Return the address that the SDK will use, without anything secret in it."""
    configured = os.getenv("OPENAI_BASE_URL", "").strip()
    if not configured:
        return _OPENAI_PREWARM_URL
    endpoint = urlsplit(configured)
    if endpoint.scheme != "https" or not endpoint.netloc or "@" in endpoint.netloc:
        return None
    return f"https://{endpoint.netloc}/"


async def prewarm_openai_http_origin(*, timeout_seconds: float = 2.0, min_interval_seconds: float = 30.0) -> bool:
    """Open an unauthenticated keep-alive TLS socket in OpenAI's shared httpx pool."""
    url = _openai_prewarm_url()
    if url is None:
        return False
    loop = asyncio.get_running_loop()
    now = time.monotonic()
    last = _OPENAI_PREWARM_LAST_AT.get(loop)
    if last is not None and (now - last) < min_interval_seconds:
        return False
    _OPENAI_PREWARM_LAST_AT[loop] = now
    try:
        openai_mod = await asyncio.to_thread(_load_openai_sdk)
        http_client = _shared_openai_http_client(openai_mod)
        if http_client is None:
            return False
        await http_client.options(
            url,
            follow_redirects=False,
            timeout=max(0.25, float(timeout_seconds)),
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        _OPENAI_PREWARM_LAST_AT.pop(loop, None)
        return False


async def close_shared_openai_http_client() -> None:
    """Close the current event loop's shared OpenAI httpx pool on shutdown."""
    loop = asyncio.get_running_loop()
    client = _OPENAI_HTTP_CLIENTS.pop(loop, None)
    _OPENAI_PREWARM_LAST_AT.pop(loop, None)
    if client is not None and not getattr(client, "is_closed", False):
        with contextlib.suppress(Exception):
            await client.aclose()


def _stopped_abnormally(choice: dict[str, Any]) -> bool:
    """Whether the model stopped partway for a reason other than its length limit.

    The visible text is then only a fragment. Callers treat it as empty, so the
    fallback model or the raw dictation is used instead.
    """
    reasons = {str(choice.get(key) or "").strip().lower() for key in ("finish_reason", "native_finish_reason")}
    return bool(reasons & {"error", "content_filter"}) or isinstance(choice.get("error"), dict)


async def _summarize_openai(prompt: str, model: str, max_output_tokens: int | None) -> str:
    """Summarize using OpenAI API."""
    api_key = _sm().Config.OPENAI_API_KEY
    if not api_key:
        raise ValueError("OpenAI API key not configured. Please add it in Settings.")

    try:
        openai = await asyncio.to_thread(_load_openai_sdk)
    except ImportError as exc:
        raise RuntimeError("openai library not installed. Run: pip install openai") from exc

    timeout_seconds = _sm()._summary_timeout_seconds()
    client_options: dict[str, Any] = {}
    if (retries_override := _sm()._summary_payload_retries_override.get()) is not None:
        client_options["max_retries"] = max(0, int(retries_override))
    shared_http_client = _shared_openai_http_client(openai)
    if shared_http_client is not None:
        client_options["http_client"] = shared_http_client
    try:
        client = openai.AsyncOpenAI(api_key=api_key, timeout=timeout_seconds, **client_options)
    except TypeError:
        # Older SDK versions or test doubles may not expose extra kwargs.
        client = openai.AsyncOpenAI(api_key=api_key)

    try:
        prefer_responses = model.startswith("gpt-5") or model in {"gpt-6-luna", "gpt-6.2-sol"}
        if prefer_responses and hasattr(client, "responses"):
            response_kwargs: dict[str, Any] = {
                "model": model,
                "input": prompt,
            }
            if max_output_tokens is not None:
                response_kwargs["max_output_tokens"] = max_output_tokens
            response = await client.responses.create(
                **response_kwargs,
            )
            content = _extract_openai_response_text(response)
            incomplete_details = getattr(response, "incomplete_details", None)
            incomplete_reason = str(getattr(incomplete_details, "reason", "") or "").strip().lower()
            if str(getattr(response, "status", "") or "").strip().lower() == "incomplete" or incomplete_reason in {
                "max_output_tokens",
                "length",
            }:
                raise _sm().SummaryOutputLimitError(
                    "OpenAI reached its native output limit before completing the response. "
                    "The partial response was discarded to avoid saving truncated content."
                )
            _sm().logger.info(f"OpenAI summarization complete: {len(content or '')} chars")
            return content or ""

        chat_kwargs: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
        }
        if max_output_tokens is not None:
            chat_kwargs["max_tokens"] = max_output_tokens
        if not prefer_responses:
            chat_kwargs["temperature"] = 0.3
        response = await client.chat.completions.create(**chat_kwargs)
        choice = response.choices[0]
        content = choice.message.content
        if str(getattr(choice, "finish_reason", "") or "").strip().lower() == "length":
            raise _sm().SummaryOutputLimitError(
                "OpenAI reached its native output limit before completing the response. "
                "The partial response was discarded to avoid saving truncated content."
            )
        if _stopped_abnormally({"finish_reason": getattr(choice, "finish_reason", "")}):
            content = ""
        _sm().logger.info(f"OpenAI summarization complete: {len(content or '')} chars")
        return content or ""

    except _sm().SummaryOutputLimitError:
        raise
    except openai.APIError as e:
        _sm().logger.error("OpenAI API error ({})", type(e).__name__)
        raise provider_transport_error(
            "openai",
            "summarization",
            status=getattr(e, "status_code", None),
            code=str(getattr(e, "code", "") or ""),
        ) from None
    except Exception as e:
        _sm().logger.error("OpenAI summarization failed ({})", type(e).__name__)
        raise provider_transport_error(
            "openai",
            "summarization",
            code=type(e).__name__,
        ) from None


def _extract_openai_response_text(response: Any) -> str:
    output_text = getattr(response, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text

    output_items = getattr(response, "output", None)
    if not isinstance(output_items, list):
        return ""

    chunks: list[str] = []
    for item in output_items:
        parts = getattr(item, "content", None)
        if not isinstance(parts, list):
            continue
        for part in parts:
            text = getattr(part, "text", None)
            if isinstance(text, str) and text:
                chunks.append(text)
    return "".join(chunks).strip()


def _build_openrouter_payload(
    prompt: str,
    models: str | Sequence[str],
    max_output_tokens: int | None,
) -> dict[str, Any]:
    normalized_models = _openrouter_model_candidates(models)

    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "reasoning": _openrouter_reasoning_config(),
    }
    if max_output_tokens is not None:
        payload["max_tokens"] = max_output_tokens
    if len(normalized_models) == 1:
        payload["model"] = _openrouter_payload_model(normalized_models[0])
        provider_order = _openrouter_provider_order_for_model(normalized_models[0])
        if provider_order:
            payload["provider"] = {
                "order": provider_order,
                "allow_fallbacks": _openrouter_provider_allow_fallbacks_for_model(normalized_models[0]),
            }
    else:
        payload["models"] = normalized_models
    return payload


_OPENROUTER_FINISH_REASONS = frozenset({"stop", "length", "content_filter", "tool_calls", "error"})
_GEMINI_FINISH_REASONS = frozenset(
    {
        "BLOCKLIST",
        "FINISH_REASON_UNSPECIFIED",
        "IMAGE_OTHER",
        "IMAGE_PROHIBITED_CONTENT",
        "IMAGE_SAFETY",
        "INVALID_IMAGE",
        "LANGUAGE",
        "MALFORMED_FUNCTION_CALL",
        "MAX_TOKENS",
        "MISSING_THOUGHT_SIGNATURE",
        "NO_IMAGE",
        "OTHER",
        "PROHIBITED_CONTENT",
        "RECITATION",
        "SAFETY",
        "SPII",
        "STOP",
        "TOO_MANY_TOOL_CALLS",
        "UNEXPECTED_TOOL_CALL",
    }
)
_GEMINI_BLOCK_REASONS = frozenset(
    {
        "BLOCKLIST",
        "BLOCK_REASON_UNSPECIFIED",
        "OTHER",
        "PROHIBITED_CONTENT",
        "SAFETY",
    }
)


def _safe_model_identifier(value: Any, *, fallback: str = "") -> str:
    candidate = str(value or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,159}", candidate):
        return candidate
    return fallback


def _safe_enum_value(value: Any, allowed: frozenset[str]) -> str:
    candidate = str(value or "").strip()
    return candidate if candidate in allowed else ""


def _safe_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _openrouter_reasoning_config() -> dict[str, Any]:
    config: dict[str, Any] = {"exclude": True}
    override = _sm()._openrouter_reasoning_effort_override.get()
    raw = (
        (override if override is not None else os.getenv("SCRIBER_SUMMARY_OPENROUTER_REASONING_EFFORT", "medium"))
        .strip()
        .lower()
    )
    if not raw:
        return config
    allowed = {"max", "xhigh", "high", "medium", "low", "minimal", "none"}
    if raw not in allowed:
        _sm().logger.warning(
            "Invalid SCRIBER_SUMMARY_sm()._OPENROUTER_REASONING_EFFORT='{}'; using 'medium'.",
            raw,
        )
        raw = "medium"
    config["effort"] = raw
    return config


def _extract_openrouter_message_content(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
                    continue
                nested_content = part.get("content")
                if isinstance(nested_content, str):
                    chunks.append(nested_content)
        return "".join(chunks)
    return ""


def _openrouter_usage_summary(data: dict[str, Any]) -> dict[str, Any]:
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return {}
    completion_details = usage.get("completion_tokens_details")
    if not isinstance(completion_details, dict):
        completion_details = {}
    return {
        "prompt_tokens": _safe_nonnegative_int(usage.get("prompt_tokens")),
        "completion_tokens": _safe_nonnegative_int(usage.get("completion_tokens")),
        "total_tokens": _safe_nonnegative_int(usage.get("total_tokens")),
        "reasoning_tokens": _safe_nonnegative_int(completion_details.get("reasoning_tokens")),
    }


def _openrouter_choice_diagnostics(choice: dict[str, Any]) -> dict[str, Any]:
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        message = {}
    content = message.get("content")
    error = choice.get("error") if isinstance(choice, dict) else None
    choice_error = {"code": provider_public_code(error.get("code")) or None} if isinstance(error, dict) else None

    reasoning = message.get("reasoning")
    reasoning_details = message.get("reasoning_details")
    content_type = type(content).__name__ if content is not None else "None"
    return {
        "finish_reason": _safe_enum_value(
            choice.get("finish_reason"),
            _OPENROUTER_FINISH_REASONS,
        )
        or None,
        "native_finish_reason": _safe_enum_value(
            choice.get("native_finish_reason"),
            _OPENROUTER_FINISH_REASONS,
        )
        or None,
        "content_type": content_type,
        "content_chars": len(_extract_openrouter_message_content(message).strip()),
        "reasoning_chars": len(reasoning.strip()) if isinstance(reasoning, str) else None,
        "reasoning_details_count": len(reasoning_details) if isinstance(reasoning_details, list) else None,
        "error": choice_error,
    }


def _extract_openrouter_response_text(data: dict[str, Any]) -> str:
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        return ""
    for choice in choices:
        if not isinstance(choice, dict) or _stopped_abnormally(choice):
            continue
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        content = _extract_openrouter_message_content(message).strip()
        if content:
            return content
    return ""


def _openrouter_empty_response_detail(data: dict[str, Any]) -> str:
    choices = data.get("choices") if isinstance(data, dict) else None
    first_choice = choices[0] if isinstance(choices, list) and choices else {}
    choice_detail = _openrouter_choice_diagnostics(first_choice) if isinstance(first_choice, dict) else {}
    usage = _openrouter_usage_summary(data)
    detail = {
        "model": _openrouter_used_model(data, "unknown"),
        "choice": choice_detail,
        "usage": usage,
    }
    return json.dumps(detail, ensure_ascii=True, sort_keys=True)


def _openrouter_primary_choice(data: dict[str, Any]) -> dict[str, Any]:
    choices = data.get("choices") if isinstance(data, dict) else None
    first_choice = choices[0] if isinstance(choices, list) and choices else {}
    return first_choice if isinstance(first_choice, dict) else {}


def _openrouter_should_retry_with_more_tokens(data: dict[str, Any]) -> bool:
    choice = _openrouter_primary_choice(data)
    finish_reason = str(choice.get("finish_reason") or "").lower()
    native_finish_reason = str(choice.get("native_finish_reason") or "").lower()
    return finish_reason == "length" or native_finish_reason == "length"


_STREAMED_CHAT_PROVIDERS = frozenset({"openrouter", "cerebras"})


async def _post_chat_completion_json(
    *,
    provider: str,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    session: aiohttp.ClientSession,
) -> dict[str, Any]:
    """Read one bounded chat response, retrying a truncated HTTP payload once."""

    retries_override = _sm()._summary_payload_retries_override.get()
    retries = (
        max(0, min(3, int(retries_override)))
        if retries_override is not None
        else _env_int("SCRIBER_SUMMARY_PAYLOAD_RETRIES", 1, min_value=0, max_value=3)
    )
    retryable_errors = (aiohttp.ClientPayloadError, aiohttp.ClientConnectionError)
    show = _sm()._summary_preview.get() if provider in _STREAMED_CHAT_PROVIDERS else None
    if show is not None:
        payload = {**payload, "stream": True}
    for attempt in range(retries + 1):
        if show is not None:
            show("")  # Nothing of a rejected answer stays visible.
        try:
            async with session.post(url, json=payload, headers=headers) as resp:
                if show is not None and resp.status < 400 and is_event_stream(resp):
                    return await read_chat_completion_stream(resp, max_bytes=8 * 1024 * 1024, on_text=show)
                raw = await _sm().read_response_text_limited(resp, 8 * 1024 * 1024)
                if resp.status >= 400:
                    raise provider_transport_error(
                        provider,
                        "summarization",
                        status=resp.status,
                        response_body=raw,
                    )
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    raise provider_transport_error(
                        provider,
                        "summarization_response",
                        code="invalid_json",
                    ) from None
        except retryable_errors as exc:
            if attempt >= retries:
                raise
            delay = min(2.0, 0.25 * (2**attempt))
            _sm().logger.warning(
                "{} summarization response body was interrupted ({}); retrying request {}/{} in {:.2f}s.",
                provider.capitalize(),
                type(exc).__name__,
                attempt + 2,
                retries + 1,
                delay,
            )
            await asyncio.sleep(delay)

    raise RuntimeError(f"{provider} summarization request ended without a response.")


async def _post_openrouter_chat_completion(
    payload: dict[str, Any],
    headers: dict[str, str],
    session: aiohttp.ClientSession,
) -> dict[str, Any]:
    return await _post_chat_completion_json(
        provider="openrouter",
        url="https://openrouter.ai/api/v1/chat/completions",
        payload=payload,
        headers=headers,
        session=session,
    )


def _openrouter_used_model(data: dict[str, Any], fallbacks: str | Sequence[str]) -> str:
    model = data.get("model") if isinstance(data, dict) else None
    candidate = _safe_model_identifier(model)
    allowed_models = {configured for configured in _sm()._MODEL_OUTPUT_TOKEN_CAPS if _is_openrouter_model(configured)}
    fallback_models = [fallbacks] if isinstance(fallbacks, str) else list(fallbacks)
    safe_fallbacks = [
        safe for fallback in fallback_models if (safe := _safe_model_identifier(fallback)) and safe != "unknown"
    ]
    allowed_models.update(safe_fallbacks)
    if candidate and any(_same_openrouter_model(candidate, allowed) for allowed in allowed_models):
        return candidate
    return safe_fallbacks[0] if safe_fallbacks else "unknown"


def _openrouter_retry_candidates(
    attempted: Sequence[str],
    *,
    used_model: str,
    allow_default_fallbacks: bool,
) -> list[str]:
    source = list(attempted)
    if allow_default_fallbacks:
        source.extend(_openrouter_fallback_models())
    retry: list[str] = []
    for candidate in source:
        if used_model and _same_openrouter_model(candidate, used_model):
            continue
        model = _openrouter_nitro_model(candidate)
        if model and model not in retry:
            retry.append(model)
    return retry


def _openrouter_retry_output_cap(models: Sequence[str], initial_max_output_tokens: int) -> int:
    model_caps = [
        _sm()._MODEL_OUTPUT_TOKEN_CAPS.get(_openrouter_nitro_model(model), initial_max_output_tokens)
        for model in models
    ]
    model_cap = max(model_caps) if model_caps else initial_max_output_tokens
    requested_cap = _env_int(
        "SCRIBER_SUMMARY_OPENROUTER_RETRY_MAX_TOKENS",
        8192,
        min_value=initial_max_output_tokens,
    )
    return max(initial_max_output_tokens, min(model_cap, requested_cap))


def _openrouter_next_output_budget(
    current_tokens: int,
    retry_cap: int,
    data: dict[str, Any],
) -> int:
    usage = _openrouter_usage_summary(data)
    completion_tokens = usage.get("completion_tokens")
    reasoning_tokens = usage.get("reasoning_tokens")
    minimum_increment = 512
    if isinstance(reasoning_tokens, int) and reasoning_tokens > 0:
        minimum_increment = max(minimum_increment, reasoning_tokens)
    if isinstance(completion_tokens, int) and completion_tokens > current_tokens:
        current_tokens = completion_tokens
    growth = _env_float("SCRIBER_SUMMARY_OPENROUTER_MAX_TOKENS_RETRY_GROWTH", 2.0, min_value=1.1)
    grown = math.ceil(current_tokens * growth)
    return min(retry_cap, max(current_tokens + minimum_increment, grown))


async def _summarize_openrouter(
    prompt: str,
    models: str | Sequence[str],
    max_output_tokens: int | None,
    *,
    require_structured_html: bool = False,
) -> str:
    """Summarize through OpenRouter Chat Completions."""
    api_key = getattr(_sm().Config, "OPENROUTER_API_KEY", "") or ""
    if not api_key:
        raise ValueError("OpenRouter API key not configured. Please add it in Settings.")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://scriber.local",
        "X-OpenRouter-Title": "Scriber",
    }
    requested_models = _openrouter_model_candidates(models)

    def bounded_attempt_models(candidates: Sequence[str]) -> list[str]:
        normalized = list(candidates)
        if _sm()._openrouter_semantic_attempt_limit_override.get() is not None:
            return normalized[:1]
        return normalized

    if _sm()._openrouter_semantic_attempt_limit_override.get() is not None:
        # Live Mic is deliberately one semantic generation. Do not expand an
        # explicitly selected direct model into OpenRouter's multi-model route.
        initial_models = bounded_attempt_models(requested_models)
    elif isinstance(models, str) and requested_models and _is_openrouter_provider_routed_model(requested_models[0]):
        initial_models = requested_models
    elif isinstance(models, str):
        initial_models = _openrouter_retry_candidates(
            requested_models,
            used_model="",
            allow_default_fallbacks=True,
        )
    else:
        initial_models = requested_models

    attempts: list[list[str]] = [initial_models]
    attempt_budgets: list[int | None] = [max_output_tokens]
    seen_attempts: set[tuple[tuple[str, ...], int | None]] = {(tuple(initial_models), max_output_tokens)}
    invalid_html_model_families: set[str] = set()
    length_limited_attempts: set[tuple[str, int | None]] = set()
    last_empty_detail = ""
    retry_cap = (
        _openrouter_retry_output_cap(initial_models, max_output_tokens) if max_output_tokens is not None else None
    )

    async with _summary_http_session("openrouter") as session:
        attempt_index = 0
        while attempt_index < len(attempts):
            attempt_limit = _sm()._openrouter_semantic_attempt_limit_override.get()
            if attempt_limit is not None and attempt_index >= attempt_limit:
                raise RuntimeError("OpenRouter Live Mic generation reached its bounded attempt limit.")
            attempt_models = attempts[attempt_index]
            attempt_max_tokens = attempt_budgets[attempt_index]
            payload = _build_openrouter_payload(prompt, attempt_models, attempt_max_tokens)
            data = await _sm()._post_openrouter_chat_completion(payload, headers, session)

            content = _extract_openrouter_response_text(data).strip()
            used_model = _openrouter_used_model(data, attempt_models)
            _sm().logger.info(
                "OpenRouter response received: {} chars (requested_models={}, response_model={})",
                len(content or ""),
                payload.get("model") or payload.get("models"),
                used_model,
            )

            length_limited = _openrouter_should_retry_with_more_tokens(data)
            already_retried_with_larger_budget = bool(
                attempt_max_tokens is not None
                and any(
                    previous_budget is not None and previous_budget < attempt_max_tokens
                    for previous_budget in attempt_budgets[:attempt_index]
                )
            )
            if length_limited:
                length_limited_attempts.add((_openrouter_model_family(used_model), attempt_max_tokens))
            if length_limited and attempt_max_tokens is None:
                last_empty_detail = _openrouter_empty_response_detail(data)
                alternate_models = _openrouter_retry_candidates(
                    attempt_models,
                    used_model=used_model,
                    allow_default_fallbacks=isinstance(models, str),
                )
                alternate_models = [
                    candidate
                    for candidate in alternate_models
                    if (_openrouter_model_family(candidate), None) not in length_limited_attempts
                ]
                alternate_models = bounded_attempt_models(alternate_models)
                alternate_key: tuple[tuple[str, ...], int | None] = (tuple(alternate_models), None)
                if alternate_models and alternate_key not in seen_attempts:
                    _sm().logger.warning(
                        "OpenRouter selected {} but it reached its native output limit. "
                        "Retrying alternate models={} without a Scriber token cap. detail={}",
                        used_model,
                        alternate_models,
                        last_empty_detail,
                    )
                    attempts.append(alternate_models)
                    attempt_budgets.append(None)
                    seen_attempts.add(alternate_key)
                    attempt_index += 1
                    continue
                raise _sm().SummaryOutputLimitError(
                    "OpenRouter reached the selected model's native output limit. "
                    "The partial summary was discarded to avoid saving truncated content."
                )
            if length_limited and content and already_retried_with_larger_budget:
                last_empty_detail = _openrouter_empty_response_detail(data)
                # OpenRouter may select the same model again when a multi-model
                # request is regenerated with a larger budget. Give one as-yet
                # untried model family the full retry budget before failing the
                # request. A model that failed only at the initial smaller
                # budget remains eligible once at this full retry budget.
                alternate_models = _openrouter_retry_candidates(
                    attempt_models,
                    used_model=used_model,
                    allow_default_fallbacks=isinstance(models, str),
                )
                alternate_models = [
                    candidate
                    for candidate in alternate_models
                    if (_openrouter_model_family(candidate), attempt_max_tokens) not in length_limited_attempts
                ]
                alternate_models = bounded_attempt_models(alternate_models)
                alternate_key = (tuple(alternate_models), attempt_max_tokens)
                if alternate_models and alternate_key not in seen_attempts:
                    _sm().logger.warning(
                        "OpenRouter stopped due length from {} after the larger-budget retry. "
                        "Retrying alternate models={} at max_tokens={}. detail={}",
                        used_model,
                        alternate_models,
                        attempt_max_tokens,
                        last_empty_detail,
                    )
                    attempts.append(alternate_models)
                    attempt_budgets.append(attempt_max_tokens)
                    seen_attempts.add(alternate_key)
                    attempt_index += 1
                    continue
                raise _sm().SummaryOutputLimitError(
                    "OpenRouter hit max_tokens after the larger-budget retry "
                    f"(max_tokens={attempt_max_tokens}, detail={last_empty_detail}). "
                    "The partial summary was discarded to avoid saving truncated content."
                )

            if (
                length_limited
                and attempt_max_tokens is not None
                and retry_cap is not None
                and attempt_max_tokens < retry_cap
            ):
                last_empty_detail = _openrouter_empty_response_detail(data)
                next_max_tokens = _openrouter_next_output_budget(attempt_max_tokens, retry_cap, data)
                # A length stop without any visible content usually means the
                # selected model exhausted its budget on hidden reasoning. In
                # that case, retry the next model candidate with the larger
                # budget instead of routing straight back to the same model.
                # Partial visible output still retries the same candidate set
                # so the provider can regenerate one complete response.
                retry_models = attempt_models
                if not content:
                    alternate_models = _openrouter_retry_candidates(
                        attempt_models,
                        used_model=used_model,
                        allow_default_fallbacks=isinstance(models, str),
                    )
                    if alternate_models:
                        retry_models = alternate_models
                retry_models = bounded_attempt_models(retry_models)
                key = (tuple(retry_models), next_max_tokens)
                if key not in seen_attempts:
                    _sm().logger.warning(
                        "OpenRouter stopped due length from {} at max_tokens={}. Retrying with models={} and max_tokens={}. detail={}",
                        used_model,
                        attempt_max_tokens,
                        retry_models,
                        next_max_tokens,
                        last_empty_detail,
                    )
                    attempts.append(retry_models)
                    attempt_budgets.append(next_max_tokens)
                    seen_attempts.add(key)
                    attempt_index += 1
                    continue

            if content and not length_limited:
                if not require_structured_html:
                    _sm().logger.info(
                        "OpenRouter response accepted for caller validation: {} chars (response_model={})",
                        len(content),
                        used_model,
                    )
                    _sm()._observe_live_mic_openrouter_model(used_model)
                    return content

                try:
                    normalized_html = normalize_summary_document_html(content)
                except Exception:
                    # Treat a local parser/sanitizer failure exactly like other
                    # contract-invalid output. Never include provider content
                    # or parser details in logs or user-facing errors.
                    normalized_html = ""
                if normalized_html:
                    _sm().logger.info(
                        "OpenRouter structured summary accepted: {} chars (response_model={})",
                        len(normalized_html),
                        used_model,
                    )
                    _sm()._observe_live_mic_openrouter_model(used_model)
                    return normalized_html

                invalid_html_model_families.add(_openrouter_model_family(used_model))
                retry_models = _openrouter_retry_candidates(
                    attempt_models,
                    used_model=used_model,
                    allow_default_fallbacks=isinstance(models, str),
                )
                retry_models = [
                    candidate
                    for candidate in retry_models
                    if _openrouter_model_family(candidate) not in invalid_html_model_families
                ]
                retry_models = bounded_attempt_models(retry_models)
                retry_key = (tuple(retry_models), attempt_max_tokens)
                if retry_models and retry_key not in seen_attempts:
                    _sm().logger.warning(
                        "OpenRouter returned locally invalid structured HTML from {} "
                        "(content_chars={}). Retrying with {}.",
                        used_model,
                        len(content),
                        retry_models,
                    )
                    attempts.append(retry_models)
                    attempt_budgets.append(attempt_max_tokens)
                    seen_attempts.add(retry_key)
                    attempt_index += 1
                    continue
                raise RuntimeError(
                    "OpenRouter returned no displayable structured HTML summary "
                    "after trying the configured model candidates."
                )

            last_empty_detail = _openrouter_empty_response_detail(data)
            retry_models = _openrouter_retry_candidates(
                attempt_models,
                used_model=used_model,
                allow_default_fallbacks=isinstance(models, str),
            )
            retry_models = bounded_attempt_models(retry_models)
            retry_key = (tuple(retry_models), attempt_max_tokens)
            if retry_models and retry_key not in seen_attempts:
                _sm().logger.warning(
                    "OpenRouter returned incomplete or empty response from {}. Retrying with {}. detail={}",
                    used_model,
                    retry_models,
                    last_empty_detail,
                )
                attempts.append(retry_models)
                attempt_budgets.append(attempt_max_tokens)
                seen_attempts.add(retry_key)
                attempt_index += 1
                continue
            if _openrouter_should_retry_with_more_tokens(data):
                raise _sm().SummaryOutputLimitError(
                    "OpenRouter hit max_tokens before completing the summary "
                    f"(max_tokens={attempt_max_tokens}, detail={last_empty_detail}). "
                    "The partial summary was discarded to avoid saving truncated content."
                )
            break

        raise RuntimeError(f"OpenRouter returned empty response. detail={last_empty_detail}")


async def _post_meta_chat_completion(
    payload: dict[str, Any],
    headers: dict[str, str],
    session: aiohttp.ClientSession,
) -> dict[str, Any]:
    return await _post_chat_completion_json(
        provider="meta",
        url="https://api.meta.ai/v1/chat/completions",
        payload=payload,
        headers=headers,
        session=session,
    )


async def _summarize_meta(prompt: str, model: str, max_output_tokens: int | None) -> str:
    """Generate text with Meta's OpenAI-compatible Model API."""

    if not _is_meta_model(model):
        raise ValueError(_sm()._UNSUPPORTED_META_MODEL)
    api_key = getattr(_sm().Config, "MODEL_API_KEY", "") or ""
    if not api_key:
        raise ValueError("Meta Model API key not configured. Please add it in Settings.")

    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    if max_output_tokens is not None:
        payload["max_completion_tokens"] = max_output_tokens
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with _summary_http_session("meta") as session:
        data = await _sm()._post_meta_chat_completion(payload, headers, session)

    content = _extract_openrouter_response_text(data).strip()
    choice = _openrouter_primary_choice(data)
    finish_reason = str(choice.get("finish_reason") or "").strip().lower()
    _sm().logger.info(
        "Meta Model API response received: {} chars (model={}, finish_reason={})",
        len(content),
        model,
        finish_reason or "unknown",
    )
    if finish_reason == "length":
        raise _sm().SummaryOutputLimitError(
            "Meta Model API reached its output limit before completing the response. "
            "The partial response was discarded to avoid saving truncated content."
        )
    if not content:
        raise RuntimeError("Meta Model API returned an empty response.")
    _sm().logger.info(
        "Meta Model API response accepted for caller validation: {} chars (model={})",
        len(content),
        model,
    )
    return content


async def _summarize_cerebras(prompt: str, model: str, max_output_tokens: int | None) -> str:
    """Generate text through direct Cerebras OpenAI-compatible Chat Completions."""
    api_key = getattr(_sm().Config, "CEREBRAS_API_KEY", "") or ""
    if not api_key:
        raise ValueError("Cerebras API key not configured. Please add it in Settings.")

    payload = _build_cerebras_payload(prompt, model, max_output_tokens)
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    async with _summary_http_session("cerebras") as session:
        data = await _post_chat_completion_json(
            provider="cerebras",
            url="https://api.cerebras.ai/v1/chat/completions",
            payload=payload,
            headers=headers,
            session=session,
        )
        content = _extract_openrouter_response_text(data).strip()
        if _openrouter_should_retry_with_more_tokens(data):
            raise _sm().SummaryOutputLimitError(
                "Cerebras reached its native output limit before completing the response. "
                "The partial response was discarded to avoid saving truncated content."
            )
        if not content:
            detail = _openrouter_empty_response_detail(data)
            raise RuntimeError(f"Cerebras returned empty response. detail={detail}")
        _sm().logger.info(
            "Cerebras text generation complete: {} chars (model={})",
            len(content),
            payload["model"],
        )
        return content


def _build_cerebras_payload(
    prompt: str,
    model: str,
    max_output_tokens: int | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": _cerebras_model_id(model),
        "messages": [{"role": "user", "content": prompt}],
    }
    if max_output_tokens is not None:
        payload["max_tokens"] = max_output_tokens
    return payload


def _build_gemini_payload(prompt: str, model: str, _max_output_tokens: int | None) -> dict[str, Any]:
    generation_config: dict[str, Any] = {}
    temperature_raw = os.getenv("SCRIBER_SUMMARY_GEMINI_TEMPERATURE", "").strip()
    if temperature_raw:
        generation_config["temperature"] = min(1.0, max(0.0, float(temperature_raw)))

    thinking_level = _gemini_thinking_level_for_model(model)
    if thinking_level is not None:
        generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}

    return {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": generation_config,
    }


def _gemini_error_code(response_body: str) -> str:
    """Recognize Google's fixed invalid-key response without retaining its body."""

    try:
        payload = json.loads(response_body)
    except TypeError, ValueError, json.JSONDecodeError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return ""
    status = str(error.get("status") or "").strip().casefold()
    message = str(error.get("message") or "").strip().casefold()
    if status == "invalid_argument" and (
        message.startswith("api key not valid") or message.startswith("api key invalid") or "api_key_invalid" in message
    ):
        return "authentication_error"
    return ""


async def _post_gemini_generate_content(
    session: aiohttp.ClientSession,
    url: str,
    payload: dict[str, Any],
    *,
    retries: int,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    last_error: ProviderTransportError | None = None
    show = _sm()._summary_preview.get()
    if show is not None:
        url = url.replace(":generateContent?", ":streamGenerateContent?alt=sse&", 1)

    for attempt in range(retries + 1):
        if show is not None:
            show("")  # Nothing of a rejected answer stays visible.
        async with session.post(url, json=payload) as resp:
            if show is not None and resp.status < 400 and is_event_stream(resp):
                return await read_gemini_stream(resp, max_bytes=8 * 1024 * 1024, on_text=show)
            raw = await _sm().read_response_text_limited(resp, 8 * 1024 * 1024)
            if resp.status >= 400:
                gemini_code = _gemini_error_code(raw)
                err = provider_transport_error(
                    "gemini",
                    "summarization",
                    status=resp.status,
                    response_body=raw,
                    code=gemini_code,
                    retryable=False if gemini_code == "authentication_error" else None,
                )
                if resp.status in {429, 500, 503} and attempt < retries:
                    delay = min(8.0, 1.5 * (2**attempt))
                    _sm().logger.warning(
                        "Gemini API transient error (status={}) on attempt {}/{}. Retrying in {:.1f}s.",
                        resp.status,
                        attempt + 1,
                        retries + 1,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    last_error = err
                    continue
                raise err
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                raise provider_transport_error(
                    "gemini",
                    "summarization_response",
                    code="invalid_json",
                ) from None
            last_error = None
            break

    if last_error is not None:
        raise last_error
    return data


def _extract_gemini_response(data: dict[str, Any]) -> tuple[str, str | None, Any, Any]:
    candidates = data.get("candidates", []) if isinstance(data, dict) else []
    first = candidates[0] if candidates else {}
    content_parts = first.get("content", {}).get("parts", []) if isinstance(first, dict) else []
    content = "".join(
        part.get("text", "") for part in content_parts if isinstance(part, dict) and isinstance(part.get("text"), str)
    ).strip()

    finish_reason = (
        _safe_enum_value(
            first.get("finishReason"),
            _GEMINI_FINISH_REASONS,
        )
        or None
        if isinstance(first, dict)
        else None
    )
    usage = data.get("usageMetadata", {}) if isinstance(data, dict) else {}
    candidate_tokens = _safe_nonnegative_int(usage.get("candidatesTokenCount")) if isinstance(usage, dict) else None
    total_tokens = _safe_nonnegative_int(usage.get("totalTokenCount")) if isinstance(usage, dict) else None
    return content, finish_reason, candidate_tokens, total_tokens


async def _summarize_gemini(prompt: str, model: str, _max_output_tokens: int | None) -> str:
    """Summarize using Google Gemini API."""
    api_key = _sm().Config.GOOGLE_API_KEY
    if not api_key:
        raise ValueError("Gemini API key not configured. Please add it in Settings.")

    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        retries_override = _sm()._summary_payload_retries_override.get()
        http_retries = (
            max(0, int(retries_override))
            if retries_override is not None
            else _env_int("SCRIBER_SUMMARY_GEMINI_RETRIES", 2, min_value=0)
        )
        async with _summary_http_session("gemini") as session:
            payload = _build_gemini_payload(prompt, model, None)
            data = await _sm()._post_gemini_generate_content(
                session,
                url,
                payload,
                retries=http_retries,
            )
            content, finish_reason, candidate_tokens, total_tokens = _extract_gemini_response(data)

            _sm().logger.info(
                "Gemini summarization complete: {} chars (finish_reason={}, candidate_tokens={}, total_tokens={}; provider chose output length)",
                len(content or ""),
                finish_reason,
                candidate_tokens,
                total_tokens,
            )

            if finish_reason == "MAX_TOKENS":
                raise _sm().SummaryOutputLimitError(
                    "Gemini hit its native MAX_TOKENS limit before completing the summary "
                    f"(candidate_tokens={candidate_tokens}, total_tokens={total_tokens}). "
                    "The partial summary was discarded to avoid saving truncated content."
                )

            if finish_reason not in {None, "STOP", "FINISH_REASON_UNSPECIFIED"}:
                # A safety or recitation stop leaves only the beginning.
                content = ""

            if not content:
                feedback = data.get("promptFeedback") if isinstance(data, dict) else None
                block_reason = (
                    _safe_enum_value(
                        feedback.get("blockReason"),
                        _GEMINI_BLOCK_REASONS,
                    )
                    if isinstance(feedback, dict)
                    else ""
                )
                raise provider_transport_error(
                    "gemini",
                    "summarization_response",
                    code=block_reason or "empty_response",
                )

            return content

    except RuntimeError:
        raise
    except Exception as e:
        _sm().logger.error("Gemini summarization failed ({})", type(e).__name__)
        raise provider_transport_error(
            "gemini",
            "summarization",
            code=type(e).__name__,
        ) from None
