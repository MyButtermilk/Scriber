"""Delete remote copies and finish closing handshakes without holding back text."""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable

from src.runtime.task_supervisor import AsyncTaskSupervisor


async def delete_remote_copies(
    delete: Callable[[], Awaitable[None]], tasks: AsyncTaskSupervisor | None, *, name: str
) -> None:
    """Let ``tasks`` own the deletion, or finish it here when nothing outlives the caller.

    The owner of ``tasks`` must drain them before it closes the HTTP session that
    ``delete`` uses. A sealed supervisor accepts no work, so shutdown deletes inline.
    """
    if tasks is None or tasks.spawn(delete(), name=name) is None:
        await delete()


async def close_transport_in_background(
    close: Callable[[], Awaitable[None]], tasks: AsyncTaskSupervisor | None, *, name: str
) -> None:
    """Finish a closing WebSocket handshake without holding back finalized text.

    Callers must already have received every final transcript and stopped their
    receive task so no late frame can enter the pipeline. When ``tasks`` is
    absent or sealed at shutdown, the close runs inline.
    """

    async def _run() -> None:
        with contextlib.suppress(Exception):
            await close()

    if tasks is None or tasks.spawn(_run(), name=name) is None:
        await _run()
