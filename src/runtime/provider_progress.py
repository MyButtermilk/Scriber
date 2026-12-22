"""Best-effort progress notifications shared by transcription providers."""

from collections.abc import Callable

from loguru import logger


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
