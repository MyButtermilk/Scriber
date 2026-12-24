"""Slow Windows queries that run beside the rest of startup.

The frozen launcher and the application worker share this module. PyInstaller
freezes the launcher as the entry script, so nothing can import state from it.
"""

from __future__ import annotations

import mimetypes
import platform
import threading

_WARMUP_LOCK = threading.Lock()
_PLATFORM_WARMUP_STARTED = False
_MIMETYPES_WARMUP_THREAD: threading.Thread | None = None


def start_startup_warmups() -> threading.Thread | None:
    """Overlap slow Windows WMI and registry MIME scans with startup work."""

    global _PLATFORM_WARMUP_STARTED, _MIMETYPES_WARMUP_THREAD
    with _WARMUP_LOCK:
        if not _PLATFORM_WARMUP_STARTED:
            _PLATFORM_WARMUP_STARTED = True
            threading.Thread(
                target=platform.uname,
                name="platform-query",
                daemon=True,
            ).start()
        if _MIMETYPES_WARMUP_THREAD is None and not mimetypes.inited:
            thread = threading.Thread(
                target=mimetypes.init,
                name="mimetypes-init",
                daemon=True,
            )
            thread.start()
            _MIMETYPES_WARMUP_THREAD = thread
        return _MIMETYPES_WARMUP_THREAD


def wait_for_mimetypes_warmup() -> None:
    """Ensure mimetypes.init() finished before aiohttp.web_fileresponse reads it."""

    thread = _MIMETYPES_WARMUP_THREAD
    if thread is not None and thread.is_alive():
        thread.join()
