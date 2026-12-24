"""Return the space of deleted rows to the disk.

SQLite keeps the pages of deleted rows in the file for later use. ``VACUUM``
rebuilds the file in one transaction: a crash, a full disk or an interruption
leaves the old content in place. Readers continue meanwhile. Writers wait while
the finished copy is written back, about four seconds for 375 MB of content.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path

_MIN_FREE_BYTES = 64 * 1024 * 1024
_MIN_FREE_SHARE = 0.25
_DISK_RESERVE_BYTES = 256 * 1024 * 1024
_PROGRESS_STEPS = 2_000


def _sizes(connection: sqlite3.Connection) -> tuple[int, int]:
    page_size, pages, free = (
        int(connection.execute(f"PRAGMA {name}").fetchone()[0])
        for name in ("page_size", "page_count", "freelist_count")
    )
    return pages * page_size, free * page_size


def is_worth_reclaiming(connection: sqlite3.Connection) -> bool:
    total, free = _sizes(connection)
    return free >= _MIN_FREE_BYTES and free >= total * _MIN_FREE_SHARE


def reclaim_free_space(connection: sqlite3.Connection, database: Path, may_continue: Callable[[], bool]) -> int | None:
    """Shrink the file and return the bytes gained, or ``None`` if interrupted."""
    total, free = _sizes(connection)
    # The copy is built in the temporary directory and returns through the WAL.
    needed = 2 * (total - free) + _DISK_RESERVE_BYTES
    if any(shutil.disk_usage(folder).free < needed for folder in (database.parent, tempfile.gettempdir())):
        return 0
    connection.set_progress_handler(lambda: not may_continue(), _PROGRESS_STEPS)
    try:
        connection.execute("VACUUM")
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY):
            return None
        raise
    finally:
        connection.set_progress_handler(None, 0)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    return total - _sizes(connection)[0]
