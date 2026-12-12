"""A foreign close must never free a SQLite connection under a running call."""

from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from src import database
from src.data.job_store import JobStore
from src.data.latency_metrics_store import LatencyMetricsStore
from src.data.meeting_import_store import MeetingImportStore
from src.data.transcript_artifact_store import TranscriptArtifactStore
from src.runtime import sqlite_guard
from src.runtime.sqlite_guard import GuardedConnection, GuardedCursor


@pytest.mark.parametrize("operation", ["claim", "captions", "history"])
def test_worker_can_write_after_file_commit_with_live_setup_cursors(tmp_path, monkeypatch, operation):
    # Holding the Python cursor must not leave the journal PRAGMA pending at
    # SQLite's first result row. The next COMMIT on this worker would fail.
    database._close_all_connections()
    path = tmp_path / "transcripts.db"
    monkeypatch.setattr(database, "_DB_PATH", path)
    database.init_database()
    store = JobStore(path)
    try:
        file = store.enqueue(transcript_id="file", job_type="file")
        video = store.enqueue(transcript_id="video", job_type="youtube")
        assert store.mark_running(file.id)
        if operation != "claim":
            assert store.mark_running(video.id)

        retained = []
        main = threading.get_ident()
        cursor = GuardedConnection.cursor
        ready = threading.Event()
        committed = threading.Event()

        def keep_cursors(self, *args, **kwargs):
            result = cursor(self, *args, **kwargs)
            if threading.get_ident() != main:
                retained.append(result)
            return result

        def process_video():
            if operation == "history":
                assert database.get_transcript_state(video.transcript_id) is None
            else:
                assert store.get(video.id) is not None
            ready.set()
            assert committed.wait(5)
            if operation == "claim":
                assert store.mark_running(video.id)
            elif operation == "captions":
                assert store.freeze_execution_route(video.id, {"provider": "youtube_captions", "model": "manual"})
            else:
                database.save_transcript({"id": video.transcript_id, "type": "youtube", "status": "processing"})

        monkeypatch.setattr(GuardedConnection, "cursor", keep_cursors)
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(process_video)
            try:
                assert ready.wait(5)
                assert retained
                assert store.mark_completed(file.id)
            finally:
                committed.set()
            worker.result(timeout=5)
        assert store.get(video.id).attempts == 1
        if operation == "captions":
            assert store.get(video.id).payload["executionRoute"]["provider"] == "youtube_captions"
        if operation == "history":
            assert database.get_transcript_state(video.transcript_id) == ("youtube", "processing")
    finally:
        store.close()
        database._close_all_connections()


def test_first_wal_transition_waits_for_a_competing_writer(tmp_path, monkeypatch):
    path = tmp_path / "cold.db"
    store = sqlite_guard.ThreadLocalSQLiteStore(path, timeout=5.0)
    writer = sqlite3.connect(path)
    busy = threading.Event()
    committed = threading.Event()
    execute = GuardedConnection.execute

    def observe_busy(self, *args, **kwargs):
        try:
            return execute(self, *args, **kwargs)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                busy.set()
                assert committed.wait(5)
            raise

    monkeypatch.setattr(GuardedConnection, "execute", observe_busy)
    try:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchall() == [("delete",)]
        writer.execute("CREATE TABLE probe (v INTEGER)")
        writer.execute("INSERT INTO probe VALUES (1)")
        with ThreadPoolExecutor(max_workers=1) as pool:
            opening = pool.submit(store._connect)
            try:
                assert busy.wait(5)
                writer.commit()
            finally:
                committed.set()
            reader = opening.result(timeout=5)
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert reader.execute("SELECT v FROM probe").fetchone()[0] == 1
    finally:
        writer.close()
        store.close()


@pytest.mark.parametrize("timeout_ms", [0, 30])
def test_wal_transition_spends_only_the_configured_wait_budget(tmp_path, monkeypatch, timeout_ms):
    elapsed = 0.0

    def wait(seconds):
        nonlocal elapsed
        assert 0 < seconds <= timeout_ms / 1000 - elapsed
        elapsed += seconds

    monkeypatch.setattr(sqlite_guard, "monotonic", lambda: elapsed)
    monkeypatch.setattr(sqlite_guard, "sleep", wait)
    path = tmp_path / "busy.db"
    with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path, timeout=timeout_ms / 1000)) as conn:
        writer.execute("CREATE TABLE probe (v INTEGER)")
        writer.execute("INSERT INTO probe VALUES (1)")
        with pytest.raises(sqlite3.OperationalError) as error:
            sqlite_guard.ensure_wal(conn)
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert elapsed == pytest.approx(timeout_ms / 1000)
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == timeout_ms
        writer.commit()
        sqlite_guard.ensure_wal(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_wal_reader_does_not_assign_journal_mode_while_a_writer_is_active(tmp_path):
    path = tmp_path / "active.db"

    def read_only(action, _name, value, *_):
        if action == sqlite3.SQLITE_PRAGMA and value is not None:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(path)) as writer:
        sqlite_guard.ensure_wal(writer)
        writer.execute("CREATE TABLE probe (v INTEGER)")
        writer.execute("INSERT INTO probe VALUES (1)")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.0)) as reader:
            reader.set_authorizer(read_only)
            sqlite_guard.ensure_wal(reader)
            assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 0
            assert reader.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 0
            writer.commit()
            assert reader.execute("SELECT COUNT(*) FROM probe").fetchone()[0] == 1


def test_wal_setup_preserves_in_memory_databases_and_propagates_read_only_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_guard, "sleep", lambda _: pytest.fail("A permanent error cannot be retried"))
    with closing(sqlite3.connect(":memory:")) as memory:
        sqlite_guard.ensure_wal(memory)
        assert memory.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    path = tmp_path / "read-only.db"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("CREATE TABLE probe (v INTEGER)")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
        with pytest.raises(sqlite3.OperationalError) as error:
            sqlite_guard.ensure_wal(reader)
        assert error.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
        assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def _blocking_connection(tmp_path):
    conn = sqlite3.connect(tmp_path / "guard.db", check_same_thread=False, factory=GuardedConnection)
    conn.execute("CREATE TABLE t(x)")
    conn.executemany("INSERT INTO t VALUES (?)", [(value,) for value in range(3)])
    conn.commit()
    entered = threading.Event()
    release = threading.Event()

    def held(value):
        entered.set()
        release.wait(5)
        return value

    conn.create_function("held", 1, held)
    return conn, entered, release


def _close_in_thread(conn):
    closed = threading.Event()

    def close():
        conn.close()
        closed.set()

    thread = threading.Thread(target=close)
    thread.start()
    return thread, closed


@pytest.mark.parametrize("scope", ["statement", "transaction"])
def test_foreign_close_waits_for_the_running_native_step(tmp_path, scope):
    conn, entered, release = _blocking_connection(tmp_path)
    outcome: list[object] = []

    def owner():
        try:
            if scope == "transaction":
                with conn:
                    outcome.extend(conn.execute("SELECT held(x) FROM t ORDER BY x").fetchall())
            else:
                outcome.extend(conn.execute("SELECT held(x) FROM t ORDER BY x").fetchall())
        except sqlite3.ProgrammingError as exc:
            outcome.append(exc)

    worker = threading.Thread(target=owner)
    worker.start()
    assert entered.wait(5)

    closer, closed = _close_in_thread(conn)
    # Without the guard this close freed the statement under the running step
    # (Windows access violation; segmentation fault on Linux).
    assert not closed.wait(0.2)
    release.set()
    worker.join(5)
    closer.join(5)

    assert closed.is_set()
    if scope == "transaction":
        assert outcome == [(0,), (1,), (2,)]
    else:
        # Between two statement calls the close may win; the owner then gets
        # SQLite's ordinary closed-database error instead of a native crash.
        assert outcome == [(0,), (1,), (2,)] or isinstance(outcome[-1], sqlite3.ProgrammingError)
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_close_that_cannot_wait_leaves_the_handle_to_its_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_guard, "CLOSE_WAIT_SECONDS", 0.05)
    conn, entered, release = _blocking_connection(tmp_path)
    rows: list[tuple[int]] = []
    worker = threading.Thread(target=lambda: rows.extend(conn.execute("SELECT held(x) FROM t").fetchall()))
    worker.start()
    assert entered.wait(5)

    conn.close()
    release.set()
    worker.join(5)

    assert len(rows) == 3
    assert conn.execute("SELECT count(*) FROM t").fetchone() == (3,)
    conn.close()


def test_guarded_connection_keeps_sqlite_cursor_semantics(tmp_path):
    conn = sqlite3.connect(tmp_path / "semantics.db", factory=GuardedConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE t(x)")
    cursor = conn.executemany("INSERT INTO t VALUES (?)", [(value,) for value in range(4)])
    conn.commit()

    assert isinstance(cursor, GuardedCursor)
    assert [row["x"] for row in conn.execute("SELECT x FROM t ORDER BY x")] == [0, 1, 2, 3]
    assert len(conn.execute("SELECT x FROM t").fetchmany()) == 1
    assert len(conn.execute("SELECT x FROM t").fetchmany(3)) == 3
    with pytest.raises(RuntimeError), conn:
        conn.execute("INSERT INTO t VALUES (99)")
        raise RuntimeError("roll back")
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 4
    conn.close()


@pytest.mark.parametrize(
    ("store_factory", "foreign_keys", "isolation_level"),
    [(JobStore, 0, ""), (LatencyMetricsStore, 0, ""), (MeetingImportStore, 1, None), (TranscriptArtifactStore, 1, "")],
)
def test_thread_local_stores_open_guarded_connections(tmp_path, store_factory, foreign_keys, isolation_level):
    store = store_factory(tmp_path / "store.db")
    try:
        main = store._connect()
        assert isinstance(main, GuardedConnection)
        assert main.isolation_level == isolation_level
        assert main.execute("PRAGMA foreign_keys").fetchone()[0] == foreign_keys
        assert main.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        assert main.execute("PRAGMA cache_size").fetchone()[0] == -512
        with ThreadPoolExecutor(max_workers=1) as worker:
            original = worker.submit(store._connect).result()
            assert original is not main
            assert worker.submit(store._connect).result() is original
            store.close()
            with pytest.raises(sqlite3.ProgrammingError):
                original.execute("SELECT 1")
            reopened = worker.submit(store._connect).result()
            assert reopened is not original
            assert reopened.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        store.close()


def test_shared_transcript_database_opens_guarded_connections(tmp_path, monkeypatch):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        assert isinstance(database._get_connection(), GuardedConnection)
    finally:
        database._close_all_connections()
