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
