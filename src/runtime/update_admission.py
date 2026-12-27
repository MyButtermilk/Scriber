"""Loop-local admission shared by HTTP, native microphone and background work."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any


class UpdateAdmission:
    """Work wins until the final synchronous compare and shutdown decision."""

    def __init__(self) -> None:
        self._active = 0
        self._generation = 0
        self._closed = False

    @property
    def idle_generation(self) -> int | None:
        return None if self._closed or self._active else self._generation

    @asynccontextmanager
    async def activity(self) -> AsyncIterator[bool]:
        if self._closed:
            yield False
            return
        # A request that finishes while the final database read is suspended
        # must still invalidate it. No task list or request data is retained.
        self._generation += 1
        self._active += 1
        try:
            yield True
        finally:
            self._active -= 1

    def commit_shutdown(self, generation: int, stop: asyncio.Event) -> bool:
        # No await between comparing the snapshot, closing admission and waking
        # run_server. Even a lost HTTP acknowledgement cannot strand a live
        # server behind a reservation that only the original client can clear.
        if stop.is_set() or self.idle_generation != generation:
            return False
        self._closed = True
        stop.set()
        return True


def update_admission_for(controller: Any) -> UpdateAdmission:
    """Share one gate even for controllers created before the aiohttp app."""
    admission = getattr(controller, "_update_admission", None)
    if not isinstance(admission, UpdateAdmission):
        admission = UpdateAdmission()
        controller._update_admission = admission
    return admission
