"""Delete a recording's copies at the provider without holding back its text."""

from __future__ import annotations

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
