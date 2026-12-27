"""Application-owned HTTP transport for provider requests.

The transport is deliberately bound to the asyncio loop that first uses it.
Provider sessions therefore retain DNS and TCP/TLS state between sequential
dictations without ever crossing an event-loop boundary.  Trace diagnostics
are bounded and contain only opaque flow/origin identifiers plus timings; URL
paths, query strings, headers, bodies, filenames, and transcript text never
cross this boundary.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import socket
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import aiohttp

from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.env_values import env_float, env_int

_TRACE_LIMIT = 128
_PROVIDER_LIMIT = 48
_MARKER_LIMIT = 64
# Renew an idle socket well before the pool drops it.
_KEEP_WARM_FRACTION = 0.75
# A late Live Mic finalizer can hand off a DELETE after the normal shutdown
# drain. Give *all* such requests one last shared window before closing the pool.
_LATE_DELETE_GRACE_SECONDS = 1.0
_LATE_DELETE_CANCEL_SECONDS = 0.25


def _keepalive_seconds_setting() -> float:
    return env_float("SCRIBER_PROVIDER_HTTP_KEEPALIVE_SECONDS", 60.0, minimum=5.0, maximum=300.0)


class ProviderRequestAcceptanceUnknown(RuntimeError):
    """A billable request may have reached the provider.

    Callers must not automatically replay the audio or try a second format for
    this failure class.  The original exception remains available through
    normal exception chaining, while the public message stays bounded and does
    not copy provider response bodies.
    """

    provider_request_may_be_committed = True

    def __init__(self, provider: str) -> None:
        self.provider = _bounded_label(provider, limit=_PROVIDER_LIMIT)
        super().__init__(f"{self.provider} request outcome is unknown; automatic replay is disabled")


class _ProviderHttpSessionView:
    """Delegate to one session while attaching privacy-safe trace context."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        owner: ProviderHttpTransport,
        provider: str,
        marker: Callable[..., None] | None,
    ) -> None:
        self._session = session
        self._owner = owner
        self._provider = provider
        self._marker = marker

    def _kwargs(self, kwargs: Mapping[str, Any], *, notify: bool = True) -> dict[str, Any]:
        prepared = dict(kwargs)
        prepared.setdefault(
            "trace_request_ctx",
            ProviderHttpTransport.trace_request_context(
                provider=self._provider,
                marker=self._marker if notify else None,
            ),
        )
        return prepared

    def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        return self._session.request(method, url, **self._kwargs(kwargs, notify=method.upper() != "DELETE"))

    def get(self, url: Any, **kwargs: Any) -> Any:
        return self._session.get(url, **self._kwargs(kwargs))

    def post(self, url: Any, **kwargs: Any) -> Any:
        return self._session.post(url, **self._kwargs(kwargs))

    def put(self, url: Any, **kwargs: Any) -> Any:
        return self._session.put(url, **self._kwargs(kwargs))

    def patch(self, url: Any, **kwargs: Any) -> Any:
        return self._session.patch(url, **self._kwargs(kwargs))

    def delete(self, url: Any, **kwargs: Any) -> Any:
        # A late cleanup must never move a completed transcription's request
        # state back to request_started. Keep the redacted pool trace itself.
        return self._session.delete(url, **self._kwargs(kwargs, notify=False))

    def head(self, url: Any, **kwargs: Any) -> Any:
        return self._session.head(url, **self._kwargs(kwargs))

    def options(self, url: Any, **kwargs: Any) -> Any:
        return self._session.options(url, **self._kwargs(kwargs))

    def clear_dns_cache(self, host: str | None = None, port: int | None = None) -> None:
        connector = getattr(self._session, "connector", None)
        clear = getattr(connector, "clear_dns_cache", None)
        if callable(clear):
            clear(host, port)

    def __getattr__(self, name: str) -> Any:
        # WebSocket transports and uncommon ClientSession attributes retain
        # native behavior. Batch HTTP verbs above are the traced boundary.
        return getattr(self._session, name)


class _ProviderHttpBorrow:
    """Lease-bound provider-session facade authorized through shutdown."""

    def __init__(self, owner: ProviderHttpTransport) -> None:
        self._owner = owner
        self._active = True

    async def session_view(
        self,
        *,
        provider: str,
        marker: Callable[..., None] | None = None,
    ) -> Any:
        return await self._owner._session_view_for_borrow(
            self,
            provider=provider,
            marker=marker,
        )


def _bounded_label(value: Any, *, limit: int) -> str:
    text = str(value or "").strip().lower()
    if not text or len(text) > limit:
        return "unknown"
    return text if all(ch.isalnum() or ch in "._-" for ch in text) else "unknown"


def _origin_hash(url: Any) -> str:
    try:
        scheme = str(url.scheme or "").lower()
        host = str(url.host or "").lower()
        port = int(url.port) if url.port is not None else (443 if scheme == "https" else 80)
    except Exception:
        return "unknown"
    if scheme not in {"http", "https", "ws", "wss"} or not host:
        return "unknown"
    origin = f"{scheme}://{host}:{port}"
    return hashlib.sha256(origin.encode("utf-8")).hexdigest()[:16]


class ProviderHttpTransport:
    """Own one reusable, bounded :class:`aiohttp.ClientSession` per app loop."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._session: aiohttp.ClientSession | None = None
        self._completed: deque[dict[str, Any]] = deque(maxlen=_TRACE_LIMIT)
        self._active: dict[str, SimpleNamespace] = {}
        self._diagnostics_lock = threading.Lock()
        self._borrow_count = 0
        self._pending_deletes: set[asyncio.Future[None]] = set()
        self._close_requested = False
        self._close_task: asyncio.Task[bool] | None = None
        self._prewarmed_origins: dict[str, float] = {}
        self._keepalive_seconds = 0.0

    @property
    def is_open(self) -> bool:
        return self._session is not None and not self._session.closed

    @staticmethod
    def trace_request_context(
        *,
        provider: str,
        marker: Callable[..., None] | None = None,
    ) -> dict[str, Any]:
        """Build the only supported per-request trace context.

        ``marker`` is process-local and is never persisted in diagnostics.  It
        receives canonical latency marker names and an optional ``timestamp_ns``.
        """

        result: dict[str, Any] = {
            "provider": _bounded_label(provider, limit=_PROVIDER_LIMIT),
        }
        if callable(marker):
            result["marker"] = marker
        return result

    async def session(self) -> aiohttp.ClientSession:
        return await self._session_for_borrow(None)

    async def _session_for_borrow(
        self,
        borrow: _ProviderHttpBorrow | None,
    ) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("Provider HTTP transport cannot cross asyncio event loops")
        authorized_borrow = bool(borrow is not None and borrow._owner is self and borrow._active)
        if self._close_requested and not authorized_borrow:
            raise RuntimeError("Provider HTTP transport is closing and rejects new work")
        if self._session is not None and not self._session.closed:
            return self._session

        self._loop = loop
        self._keepalive_seconds = _keepalive_seconds_setting()
        connector = aiohttp.TCPConnector(
            family=socket.AF_UNSPEC,
            happy_eyeballs_delay=env_float(
                "SCRIBER_PROVIDER_HTTP_HAPPY_EYEBALLS_DELAY_SECONDS",
                0.05,
                minimum=0.0,
                maximum=2.0,
            ),
            interleave=1,
            ttl_dns_cache=env_int(
                "SCRIBER_PROVIDER_HTTP_DNS_TTL_SECONDS",
                300,
                minimum=0,
                maximum=3600,
            ),
            keepalive_timeout=self._keepalive_seconds,
            limit=env_int(
                "SCRIBER_PROVIDER_HTTP_CONNECTION_LIMIT",
                32,
                minimum=1,
                maximum=128,
            ),
            limit_per_host=env_int(
                "SCRIBER_PROVIDER_HTTP_CONNECTIONS_PER_HOST",
                8,
                minimum=1,
                maximum=32,
            ),
        )
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=env_float(
                "SCRIBER_PROVIDER_HTTP_CONNECT_TIMEOUT_SECONDS",
                15.0,
                minimum=1.0,
                maximum=120.0,
            ),
            sock_connect=env_float(
                "SCRIBER_PROVIDER_HTTP_SOCKET_CONNECT_TIMEOUT_SECONDS",
                15.0,
                minimum=1.0,
                maximum=120.0,
            ),
            sock_read=None,
        )
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout,
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[self._build_trace_config()],
        )
        return self._session

    def has_room_for_prewarm(self) -> bool:
        """Only add an optional request when the provider requests keep their room."""
        if self._close_requested or not self.is_open:
            return False
        connector = self._session.connector if self._session is not None else None
        if connector is None or connector.limit_per_host == 1:
            return False
        with self._diagnostics_lock:
            return connector.limit >= len(self._active) + 2

    async def prewarm_origin(
        self,
        url: str,
        *,
        provider: str,
        timeout_seconds: float = 2.0,
        min_interval_seconds: float = 30.0,
        api_key: str = "",
    ) -> bool:
        """Open a keep-alive TCP+TLS connection in the pool during recording.

        Sends an unauthenticated zero-body OPTIONS request so no credentials,
        audio, or billable API work cross the wire before user stop. After stop,
        ``api_key`` turns it into a GET of a free, authenticated ``url``. The
        response is discarded. A configured endpoint can carry credentials in its
        address. Without ``api_key`` such an address is left alone, and a query
        never leaves the process.
        """
        if self._close_requested or not url.startswith("https://"):
            return False
        target = url
        if not api_key:
            parts = urlsplit(url)
            if "@" in parts.netloc:
                return False
            target = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        now = time.monotonic()
        last = self._prewarmed_origins.get(url)
        if last is not None and (now - last) < min_interval_seconds:
            return False
        self._prewarmed_origins[url] = now
        try:
            async with self.borrow() as borrow:
                session = await self._session_for_borrow(borrow)
                async with session.request(
                    "GET" if api_key else "OPTIONS",
                    target,
                    headers={"Authorization": f"Bearer {api_key}"} if api_key else None,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=max(0.25, float(timeout_seconds))),
                    trace_request_ctx=self.trace_request_context(provider=f"{provider}_prewarm"),
                ) as resp:
                    await resp.read()
                return True
        except asyncio.CancelledError:
            raise
        except Exception:
            # Allow retry on next dictation if prewarm failed transiently.
            self._prewarmed_origins.pop(url, None)
            return False

    async def keep_origins_warm(
        self,
        origins: Sequence[tuple[str, str]],
        *,
        until: asyncio.Future[Any],
        active: Callable[[], bool],
    ) -> None:
        """Renew prewarmed sockets during a recording that outlasts the keep-alive.

        Ends with ``until`` or as soon as ``active`` turns false. Each renewal is
        the same unauthenticated, empty request as :meth:`prewarm_origin`.
        """
        interval = _keepalive_seconds_setting() * _KEEP_WARM_FRACTION
        while origins:
            now = time.monotonic()
            oldest = min(self._prewarmed_origins.get(url, now) for url, _provider in origins)
            done, _pending = await asyncio.wait((until,), timeout=max(0.0, oldest + interval - now))
            if done or self._close_requested or not active():
                return
            await asyncio.gather(
                *(self.prewarm_origin(url, provider=provider, min_interval_seconds=0.0) for url, provider in origins)
            )

    async def session_view(
        self,
        *,
        provider: str,
        marker: Callable[..., None] | None = None,
    ) -> Any:
        return await self._session_view_for_borrow(
            None,
            provider=provider,
            marker=marker,
        )

    async def _session_view_for_borrow(
        self,
        borrow: _ProviderHttpBorrow | None,
        *,
        provider: str,
        marker: Callable[..., None] | None = None,
    ) -> Any:
        return _ProviderHttpSessionView(
            await self._session_for_borrow(borrow),
            owner=self,
            provider=_bounded_label(provider, limit=_PROVIDER_LIMIT),
            marker=marker,
        )

    @staticmethod
    def owner_for_session(session: object) -> ProviderHttpTransport | None:
        """Only views supplied by the app's pool can extend its lifetime."""
        return session._owner if isinstance(session, _ProviderHttpSessionView) else None

    def retain_delete(self, task: asyncio.Future[None]) -> None:
        """Keep the session available until a supervised deletion settles."""
        self._pending_deletes.add(task)
        task.add_done_callback(self._pending_deletes.discard)

    @asynccontextmanager
    async def borrow(self) -> AsyncIterator[_ProviderHttpBorrow]:
        """Keep the owned session alive for one complete provider workflow.

        A workflow may perform a primary request followed by a fallback.  App
        shutdown can request transport closure between those requests, so the
        last active borrower starts the deferred close. A finalizer handing
        off a slow DELETE can still return its text immediately.
        """
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("Provider HTTP transport cannot cross asyncio event loops")
        if self._close_requested:
            raise RuntimeError("Provider HTTP transport is closing and rejects new work")
        if self._loop is None:
            self._loop = loop
        borrow = _ProviderHttpBorrow(self)
        self._borrow_count += 1
        try:
            yield borrow
        finally:
            borrow._active = False
            self._borrow_count -= 1
            if self._borrow_count == 0 and self._close_requested:
                if self._pending_deletes:
                    self._start_close().add_done_callback(self._observe_deferred_close)
                else:
                    await self.close()

    def _start_close(self) -> asyncio.Task[bool]:
        # Multiple shutdown callers must join the same pool teardown, including
        # a late DELETE that was still running when the first caller arrived.
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close_session(), name="provider_http_close")
        return self._close_task

    @staticmethod
    def _observe_deferred_close(task: asyncio.Task[bool]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            task.get_loop().call_exception_handler(
                {"message": f"Deferred provider session close failed ({type(error).__name__})"}
            )

    async def close(self) -> bool:
        """Seal new work and close now, or defer closure to the last borrower."""
        if self._loop is not None and self._loop is not asyncio.get_running_loop():
            raise RuntimeError("Provider HTTP transport must close on its owning event loop")
        self._close_requested = True
        if self._borrow_count:
            return False
        closed, pending_cancel = await await_with_delayed_cancellation(self._start_close())
        if pending_cancel is not None:
            raise pending_cancel
        return bool(closed)

    async def _drain_late_deletes(self) -> None:
        _, pending = await asyncio.wait(self._pending_deletes, timeout=_LATE_DELETE_GRACE_SECONDS)
        # Match the supervisor's repeated cancellation for a request writer
        # that absorbs a first cancellation. Never restart the shutdown budget.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _LATE_DELETE_CANCEL_SECONDS
        while pending:
            for task in pending:
                task.cancel()
            # cancel() only queues delivery. Even a starved loop must dispatch
            # it before closing the session. A zero timeout yields to ready
            # handlers without giving the network another waiting period.
            remaining = max(0.0, deadline - loop.time())
            _, pending = await asyncio.wait(pending, timeout=min(remaining, 0.05))
            if pending and loop.time() >= deadline:
                # The writer may have absorbed the first cancellation during
                # the stall. Give it one final delivery within the same bound.
                for task in pending:
                    task.cancel()
                await asyncio.wait(pending, timeout=0)
                break

    async def _close_session(self) -> bool:
        try:
            if self._pending_deletes:
                await self._drain_late_deletes()
        finally:
            # Loop teardown can cancel the deferred close itself during the
            # grace period, even after the last borrower handed over its text.
            session, self._session = self._session, None
            try:
                if session is not None and not session.closed:
                    await session.close()
            finally:
                self._loop = None
                with self._diagnostics_lock:
                    self._active.clear()
        return True

    def diagnostics(self) -> dict[str, Any]:
        """Return bounded, credential-free connection evidence."""

        with self._diagnostics_lock:
            items = [dict(item) for item in self._completed]
            active_count = len(self._active)
        return {
            "schemaVersion": 1,
            "sessionOpen": self.is_open,
            "closeRequested": self._close_requested,
            "activeBorrowCount": self._borrow_count,
            "activeRequestCount": active_count,
            "retainedRequestCount": len(items),
            "connectionCreatedCount": sum(1 for item in items if item.get("connection") == "created"),
            "connectionReusedCount": sum(1 for item in items if item.get("connection") == "reused"),
            "dnsCacheHitCount": sum(1 for item in items if item.get("dns") == "cache_hit"),
            "dnsCacheMissCount": sum(1 for item in items if item.get("dns") == "cache_miss"),
            "items": items,
        }

    def _build_trace_config(self) -> aiohttp.TraceConfig:
        class TraceContext(SimpleNamespace):
            def __init__(self, *, trace_request_ctx: Any = None) -> None:
                request_ctx = trace_request_ctx if isinstance(trace_request_ctx, Mapping) else {}
                super().__init__(
                    flow_id=uuid4().hex,
                    provider=_bounded_label(request_ctx.get("provider"), limit=_PROVIDER_LIMIT),
                    marker=request_ctx.get("marker") if callable(request_ctx.get("marker")) else None,
                    started_ns=0,
                    origin_hash="unknown",
                    dns="not_observed",
                    dns_started_ns=0,
                    dns_duration_ms=None,
                    connection="not_observed",
                    connection_started_ns=0,
                    connection_duration_ms=None,
                    queue_started_ns=0,
                    queue_duration_ms=None,
                    first_request_chunk_ns=0,
                    last_request_chunk_ns=0,
                    request_chunk_count=0,
                    response_headers_ns=0,
                    first_response_chunk_ns=0,
                    response_chunk_count=0,
                    completed_item=None,
                    outcome="active",
                )

        trace = aiohttp.TraceConfig(trace_config_ctx_factory=TraceContext)

        async def request_start(_session: Any, ctx: SimpleNamespace, params: Any) -> None:
            now = time.perf_counter_ns()
            ctx.started_ns = now
            ctx.origin_hash = _origin_hash(params.url)
            with self._diagnostics_lock:
                self._active[ctx.flow_id] = ctx
            self._emit_marker(ctx, "request_started", now)

        async def dns_start(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.dns_started_ns = time.perf_counter_ns()
            ctx.dns = "cache_miss"

        async def dns_end(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            now = time.perf_counter_ns()
            if ctx.dns_started_ns:
                ctx.dns_duration_ms = (now - ctx.dns_started_ns) / 1_000_000

        async def dns_hit(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.dns = "cache_hit"

        async def dns_miss(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.dns = "cache_miss"

        async def connection_start(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.connection_started_ns = time.perf_counter_ns()

        async def connection_end(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            now = time.perf_counter_ns()
            ctx.connection = "created"
            if ctx.connection_started_ns:
                ctx.connection_duration_ms = (now - ctx.connection_started_ns) / 1_000_000

        async def connection_reused(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.connection = "reused"

        async def queue_start(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.queue_started_ns = time.perf_counter_ns()

        async def queue_end(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            if ctx.queue_started_ns:
                ctx.queue_duration_ms = (time.perf_counter_ns() - ctx.queue_started_ns) / 1_000_000

        async def request_chunk(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            now = time.perf_counter_ns()
            ctx.request_chunk_count += 1
            ctx.last_request_chunk_ns = now
            if not ctx.first_request_chunk_ns:
                ctx.first_request_chunk_ns = now
                self._emit_marker(ctx, "first_request_chunk_sent", now)

        async def response_chunk(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            now = time.perf_counter_ns()
            ctx.response_chunk_count += 1
            if not ctx.first_response_chunk_ns:
                ctx.first_response_chunk_ns = now
                self._emit_marker(ctx, "first_response_chunk_received", now)
            completed_item = getattr(ctx, "completed_item", None)
            if isinstance(completed_item, dict):
                with self._diagnostics_lock:
                    completed_item["outcome"] = "response_body"
                    completed_item["responseChunkCount"] = min(
                        1_000_000,
                        int(ctx.response_chunk_count),
                    )
                    if ctx.response_headers_ns:
                        completed_item["headersToLastBodyChunkMs"] = round(
                            max(0.0, (now - ctx.response_headers_ns) / 1_000_000),
                            3,
                        )

        async def request_end(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.response_headers_ns = time.perf_counter_ns()
            ctx.outcome = "response_headers"
            self._complete_trace(ctx)
            self._emit_marker(
                ctx,
                "response_headers_received",
                ctx.response_headers_ns,
            )

        async def request_exception(_session: Any, ctx: SimpleNamespace, _params: Any) -> None:
            ctx.outcome = "exception"
            self._complete_trace(ctx)

        trace.on_request_start.append(request_start)
        trace.on_dns_resolvehost_start.append(dns_start)
        trace.on_dns_resolvehost_end.append(dns_end)
        trace.on_dns_cache_hit.append(dns_hit)
        trace.on_dns_cache_miss.append(dns_miss)
        trace.on_connection_create_start.append(connection_start)
        trace.on_connection_create_end.append(connection_end)
        trace.on_connection_reuseconn.append(connection_reused)
        trace.on_connection_queued_start.append(queue_start)
        trace.on_connection_queued_end.append(queue_end)
        trace.on_request_chunk_sent.append(request_chunk)
        trace.on_response_chunk_received.append(response_chunk)
        trace.on_request_end.append(request_end)
        trace.on_request_exception.append(request_exception)
        return trace

    @staticmethod
    def _emit_marker(ctx: SimpleNamespace, name: str, timestamp_ns: int) -> None:
        marker = getattr(ctx, "marker", None)
        if not callable(marker):
            return
        try:
            marker(_bounded_label(name, limit=_MARKER_LIMIT), timestamp_ns=timestamp_ns)
        except TypeError:
            try:
                marker(_bounded_label(name, limit=_MARKER_LIMIT))
            except Exception:
                # Legacy callbacks are just as optional as timestamp-aware ones.
                return
        except Exception:
            # Diagnostics must never perturb a provider request.
            return

    def _complete_trace(self, ctx: SimpleNamespace) -> None:
        now = time.perf_counter_ns()
        if ctx.last_request_chunk_ns:
            self._emit_marker(ctx, "last_request_chunk_sent", ctx.last_request_chunk_ns)
        item: dict[str, Any] = {
            "flowId": ctx.flow_id,
            "provider": ctx.provider,
            "originHash": ctx.origin_hash,
            "outcome": ctx.outcome,
            "connection": ctx.connection,
            "dns": ctx.dns,
            "requestChunkCount": min(1_000_000, int(ctx.request_chunk_count)),
            "responseChunkCount": min(1_000_000, int(ctx.response_chunk_count)),
            "totalToHeadersMs": (round((now - ctx.started_ns) / 1_000_000, 3) if ctx.started_ns else None),
        }
        for key, value in (
            ("dnsMs", ctx.dns_duration_ms),
            ("connectionMs", ctx.connection_duration_ms),
            ("connectionQueueMs", ctx.queue_duration_ms),
        ):
            if isinstance(value, (int, float)) and math.isfinite(float(value)):
                item[key] = round(max(0.0, float(value)), 3)
        with self._diagnostics_lock:
            self._active.pop(ctx.flow_id, None)
            self._completed.append(item)
            ctx.completed_item = item


__all__ = ["ProviderHttpTransport", "ProviderRequestAcceptanceUnknown"]
