"""Delete remote copies and finish closing handshakes without holding back text."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable

from src.runtime.provider_http import ProviderHttpTransport
from src.runtime.task_supervisor import AsyncTaskSupervisor

# aiohttp starts its own close timeout again with every frame that arrives.
_CLOSE_TIMEOUT_SECONDS = 12.0


async def delete_remote_copies(
    delete: Callable[[], Awaitable[None]],
    tasks: AsyncTaskSupervisor | None,
    *,
    name: str,
    transport: ProviderHttpTransport | None = None,
) -> None:
    """Let ``tasks`` own the deletion, or finish it here when nothing outlives the caller.

    The owner of ``tasks`` must drain them before it closes the HTTP session that
    ``delete`` uses. A sealed supervisor accepts no work, so shutdown deletes inline.
    """
    if tasks is not None and (pending := tasks.spawn(delete(), name=name)) is not None:
        if transport is not None:
            transport.retain_delete(pending)
        return
    await delete()


@contextlib.asynccontextmanager
async def remote_copy(
    session: object,
    tasks: AsyncTaskSupervisor | None,
    *,
    name: str,
    delete: Callable[[str], Awaitable[None]],
) -> AsyncIterator[Callable[[object], str]]:
    """Own a provider copy from the instant its creation response gives us an ID.

    Record the ID *inside* the response context. Its exit can still be cancelled
    while aiohttp joins the request writer. A live finalizer borrows its session
    until it hands the deletion over, even when it outlasts the shutdown drain.
    """
    identifier = ""

    def remember(value: object) -> str:
        nonlocal identifier
        identifier = str(value or "").strip()
        return identifier

    transport = ProviderHttpTransport.owner_for_session(session) if tasks is not None else None
    async with transport.borrow() if transport is not None else contextlib.nullcontext():
        try:
            yield remember
        finally:
            if identifier:
                await delete_remote_copies(lambda: delete(identifier), tasks, name=name, transport=transport)


async def close_transport_in_background(
    close: Callable[[], Awaitable[None]], tasks: AsyncTaskSupervisor | None, *, name: str
) -> None:
    """Finish a closing WebSocket handshake without holding back finalized text.

    Callers must already have received every final transcript and stopped their
    receive task so no late frame can enter the pipeline. When ``tasks`` is
    absent or sealed at shutdown, the close runs inline. A peer that keeps the
    handshake open is cut off: ``close`` is then cancelled, which drops the
    connection, and has to release anything else it owns in ``finally``.
    """

    async def _run() -> None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(_CLOSE_TIMEOUT_SECONDS):
                await close()

    if tasks is None or tasks.spawn(_run(), name=name) is None:
        await _run()
