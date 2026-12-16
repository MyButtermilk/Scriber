"""SQLite connections that cannot be closed underneath an in-flight call.

The stores keep one connection per thread and close every thread's connection
at shutdown. ``asyncio.to_thread`` work survives cancellation of its awaiting
task, so a worker can still be inside ``sqlite3_step`` when another thread calls
``close()``. CPython then frees the native statement under the running step,
which is an access violation on Windows and a segmentation fault elsewhere.

:class:`GuardedConnection` serializes ``close()`` with every statement step and
``with connection:`` transaction on one reentrant lock. A foreign ``close()``
waits for the owner's current statement or transaction; if that does not finish
within :data:`CLOSE_WAIT_SECONDS`, the handle is left to its owner, whose next
store access opens a fresh connection and releases the retired one.
"""

from __future__ import annotations

import sqlite3
import threading
import weakref
from contextlib import suppress
from pathlib import Path
from time import monotonic, sleep
from typing import Any, cast

from loguru import logger

CLOSE_WAIT_SECONDS = 5.0


def ensure_wal(connection: sqlite3.Connection) -> None:
    """Configure a new connection before publishing it to any store."""
    started = monotonic()
    # journal_mode returns a row even when assigned. Exhaust it here: a
    # live write statement can block this worker's next transaction.
    if connection.execute("PRAGMA journal_mode").fetchall()[0][0] == "wal":
        return

    # Switching from a rollback journal can report BUSY immediately when
    # another writer holds a reserved lock. Spend the connection's existing
    # wait budget once, without starting a fresh SQLite timeout per attempt.
    timeout_ms = int(connection.execute("PRAGMA busy_timeout").fetchall()[0][0])
    deadline = started + timeout_ms / 1000
    delay = 0.005
    connection.execute("PRAGMA busy_timeout=0").fetchall()
    try:
        while True:
            try:
                connection.execute("PRAGMA journal_mode=WAL").fetchall()
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - monotonic()
                if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or remaining <= 0:
                    raise
                sleep(min(delay, remaining))
                delay = min(delay * 2, 0.1)
    finally:
        connection.execute(f"PRAGMA busy_timeout={timeout_ms}").fetchall()


class GuardedCursor(sqlite3.Cursor):
    """Cursor whose native steps hold the owning connection's usage lock."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        super().__init__(connection)
        self._usage_lock = cast(GuardedConnection, connection).usage_lock

    def _usage(self) -> threading.RLock:
        return self._usage_lock

    def execute(self, sql: str, parameters: Any = (), /) -> GuardedCursor:
        with self._usage_lock:
            super().execute(sql, parameters)
        return self

    def executemany(self, sql: str, seq_of_parameters: Any, /) -> GuardedCursor:
        with self._usage_lock:
            super().executemany(sql, seq_of_parameters)
        return self

    def executescript(self, sql_script: str, /) -> GuardedCursor:
        with self._usage_lock:
            super().executescript(sql_script)
        return self

    def fetchone(self) -> Any:
        with self._usage_lock:
            return super().fetchone()

    def fetchmany(self, size: int | None = None) -> list[Any]:
        with self._usage_lock:
            return super().fetchmany(self.arraysize if size is None else size)

    def fetchall(self) -> list[Any]:
        with self._usage_lock:
            return super().fetchall()

    def __next__(self) -> Any:
        with self._usage_lock:
            return super().__next__()


class GuardedConnection(sqlite3.Connection):
    """``sqlite3.Connection`` that a foreign thread cannot close mid-call."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.usage_lock = threading.RLock()

    def cursor(self, factory: Any = GuardedCursor) -> Any:
        return super().cursor(factory)

    def execute(self, sql: str, parameters: Any = (), /) -> GuardedCursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> GuardedCursor:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> GuardedCursor:
        return self.cursor().executescript(sql_script)

    def commit(self) -> None:
        with self.usage_lock:
            super().commit()

    def rollback(self) -> None:
        with self.usage_lock:
            super().rollback()

    def __enter__(self) -> GuardedConnection:
        # The transaction scope, not just each statement, belongs to the owner:
        # closing between statements would discard its uncommitted work.
        self.usage_lock.acquire()
        try:
            super().__enter__()
        except BaseException:
            self.usage_lock.release()
            raise
        return self

    def __exit__(self, *exc_info: Any) -> Any:
        try:
            return super().__exit__(*exc_info)
        finally:
            self.usage_lock.release()

    def close(self) -> None:
        if not self.usage_lock.acquire(timeout=CLOSE_WAIT_SECONDS):
            logger.warning("SQLite connection close deferred to its owner while a statement is still running")
            return
        try:
            super().close()
        finally:
            self.usage_lock.release()


def _close_connections(connections: list[sqlite3.Connection]) -> None:
    for connection in connections:
        with suppress(Exception):
            connection.close()


class ThreadLocalSQLiteStore:
    """Keep one guarded WAL connection per worker and store, including across reopen."""

    def __init__(
        self, path: Path, *, foreign_keys: bool = False, explicit_transactions: bool = False, timeout: float = 30.0
    ) -> None:
        self._db_path = path
        self._timeout = timeout
        self._foreign_keys = foreign_keys
        self._explicit_transactions = explicit_transactions
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self._connections_lock = threading.Lock()
        # A bound method would keep the store itself alive.
        weakref.finalize(self, _close_connections, self._connections)

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        """Apply store-specific setup once, before publishing a new worker connection."""

    def _connect(self) -> sqlite3.Connection:
        cached = getattr(self._local, "conn", None)
        if cached is not None:
            return cached
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, timeout=self._timeout, check_same_thread=False, factory=GuardedConnection)
        try:
            if self._explicit_transactions:
                conn.isolation_level = None
            conn.row_factory = sqlite3.Row
            ensure_wal(conn)
            conn.execute("PRAGMA synchronous=NORMAL")
            if self._foreign_keys:
                conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA cache_size=-512")
            self._configure_connection(conn)
        except BaseException:
            conn.close()
            raise
        with self._connections_lock:
            self._connections.append(conn)
            self._local.conn = conn
        return conn

    def close(self) -> None:
        with self._connections_lock:
            # Retire every thread's cache at once. A later call can safely
            # reopen while an old connection is finishing a transaction.
            self._local = threading.local()
            pending = self._connections.copy()
            self._connections.clear()
        _close_connections(pending)
