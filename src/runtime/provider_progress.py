"""Progress notifications and job status requests shared by transcription providers."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from loguru import logger

_REPEATABLE_JOB_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_JOB_RETRY_DELAY_SECONDS = 15.0


def report_progress(on_progress: Callable[[str], None] | None, message: str) -> None:
    if not on_progress:
        return
    try:
        on_progress(message)
    except Exception as exc:
        # Keep the caller in the log while excluding callback arguments and error contents.
        logger.opt(depth=1).debug("STT progress callback failed: {}", type(exc).__name__)


def job_poll_delay(elapsed_seconds: float, override_seconds: float | None = None) -> float:
    """Seconds until the next status request for a provider's batch job.

    A short dictation is usually done within a few seconds, and a fixed interval
    of one second held back its text for half a second on average.
    """
    if override_seconds is not None:
        return max(0.25, override_seconds)
    if elapsed_seconds < 10:
        return 0.25
    return 1.0 if elapsed_seconds < 30 else 2.0


def retry_after_seconds(header: str | None) -> float | None:
    """Read a ``Retry-After`` value in seconds or as an HTTP date. None without a valid hint."""
    value = str(header or "").strip()
    if value.isascii() and value.isdecimal():
        return float(value) if len(value) <= 10 else float("inf")
    if value:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is not None:
                return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())
        except TypeError, ValueError, OverflowError:
            pass
    return None


async def get_accepted_job[T](
    session: Any,
    url: str,
    *,
    read: Callable[[Any], Awaitable[T]],
    deadline: float,
    **request: Any,
) -> T:
    """GET the state or result of a job that the provider has already accepted.

    The job continues while the connection or the provider's gateway is down, and
    a new job would cost a second upload and payment. Repeat this GET, never a
    POST, until ``deadline`` on the event-loop clock. Then raise the last error.
    ``read`` checks and parses the response. What it raises on a usable response,
    such as a failed job, is final.
    """
    attempt = 0
    while True:
        status = retry_after = None
        try:
            async with session.get(url, **request) as response:
                status = response.status
                retry_after = retry_after_seconds(getattr(response, "headers", {}).get("Retry-After"))
                return await read(response)
        except Exception as exc:
            if status is not None and status >= 400:
                repeatable = status in _REPEATABLE_JOB_STATUSES
            else:
                repeatable = isinstance(exc, (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError))
            delay = min(_MAX_JOB_RETRY_DELAY_SECONDS, 2.0**attempt) if retry_after is None else max(1.0, retry_after)
            if not repeatable or asyncio.get_running_loop().time() + delay > deadline:
                raise
            if not attempt:
                logger.warning(
                    "Provider job status request failed ({}); repeating it while the job continues",
                    status or type(exc).__name__,
                )
        attempt = min(attempt + 1, 10)
        await asyncio.sleep(delay)
