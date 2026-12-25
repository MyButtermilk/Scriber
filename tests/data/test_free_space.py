from __future__ import annotations

import asyncio
import contextlib
import os
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from src import database, web_api_server
from src.data import free_space
from src.runtime.user_idle import seconds_since_input


@pytest.fixture(scope="module")
def fragmented_database(tmp_path_factory) -> bytes:
    """The real schema: its expression indexes need the functions of the application."""
    path = tmp_path_factory.mktemp("free-space") / "transcripts.db"
    database._close_all_connections()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database, "_DB_PATH", path)
        try:
            database.init_database()
            conn = database._get_connection()
            conn.execute("CREATE TABLE ballast (id INTEGER PRIMARY KEY, body BLOB)")
            conn.executemany("INSERT INTO ballast VALUES (?, ?)", ((i, os.urandom(40_000)) for i in range(200)))
            conn.execute("DELETE FROM ballast WHERE id % 2")
            conn.commit()
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert not busy
        finally:
            database._close_all_connections()
    return path.read_bytes()


@pytest.fixture
def connection(tmp_path, monkeypatch, fragmented_database):
    path = tmp_path / "transcripts.db"
    path.write_bytes(fragmented_database)
    monkeypatch.setattr(database, "_DB_PATH", path)
    database._close_all_connections()
    yield database._get_connection()
    database._close_all_connections()


def _reopen():
    """Windows releases the mapped files of a killed process a few milliseconds late."""
    for _ in range(100):
        try:
            return database._get_connection()
        except sqlite3.OperationalError:
            time.sleep(0.02)
    return database._get_connection()


def _content(conn) -> list[tuple]:
    return [tuple(row) for row in conn.execute("SELECT id, hex(body) FROM ballast ORDER BY id")]


def test_only_a_large_share_of_free_space_is_worth_the_rebuild(connection, monkeypatch):
    assert not free_space.is_worth_reclaiming(connection)
    monkeypatch.setattr(free_space, "_MIN_FREE_BYTES", 1_000_000)
    assert free_space.is_worth_reclaiming(connection)
    monkeypatch.setattr(free_space, "_MIN_FREE_SHARE", 0.9)
    assert not free_space.is_worth_reclaiming(connection)


def test_the_file_shrinks_and_keeps_its_content(connection):
    path = Path(database._DB_PATH)
    before, size = _content(connection), path.stat().st_size
    gained = free_space.reclaim_free_space(connection, path, lambda: True)
    assert gained and gained > 3_500_000
    assert path.stat().st_size == size - gained
    assert _content(connection) == before
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_an_open_reader_never_makes_the_rebuild_wait(connection):
    path = Path(database._DB_PATH)
    before = _content(connection)
    with contextlib.closing(sqlite3.connect(path)) as reader:
        rows = reader.execute("SELECT id FROM ballast")
        rows.fetchone()
        started = time.monotonic()
        assert free_space.reclaim_free_space(connection, path, lambda: True)
        assert time.monotonic() - started < 5
        rows.close()
    # Only this one operation gives up at once.
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    assert _content(connection) == before


def test_new_work_interrupts_the_rebuild_without_a_trace(connection, monkeypatch):
    monkeypatch.setattr(free_space, "_PROGRESS_STEPS", 20)
    path = Path(database._DB_PATH)
    before, size = _content(connection), path.stat().st_size
    assert free_space.reclaim_free_space(connection, path, lambda: False) is None
    assert path.stat().st_size == size
    assert _content(connection) == before
    # The connection stays usable for the thread that owns it.
    connection.execute("DELETE FROM ballast WHERE id = 0")
    connection.commit()


def test_a_full_disk_leaves_the_file_alone(connection, monkeypatch):
    monkeypatch.setattr(free_space.shutil, "disk_usage", lambda _path: types.SimpleNamespace(free=1_000_000))
    assert free_space.reclaim_free_space(connection, Path(database._DB_PATH), lambda: True) == 0


def test_a_killed_rebuild_loses_nothing(connection, tmp_path):
    path = Path(database._DB_PATH)
    before = _content(connection)
    database._close_all_connections()
    code = (
        "import sqlite3,sys\n"
        "c=sqlite3.connect(sys.argv[1])\n"
        "c.create_function('scriber_youtube_key',1,lambda v:v,deterministic=True)\n"
        "c.create_function('scriber_summary_text',2,lambda a,b:a,deterministic=True)\n"
        "print('ready',flush=True)\n"
        "while True: c.execute('VACUUM')\n"
    )
    for delay in (0.01, 0.05, 0.12):
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c", code, str(path)], stdout=subprocess.PIPE)
        assert child.stdout is not None
        child.stdout.readline()
        time.sleep(delay)
        child.kill()
        child.wait()
        child.stdout.close()
        reopened = _reopen()
        assert _content(reopened) == before
        assert reopened.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        database._close_all_connections()


@pytest.mark.asyncio
async def test_the_rebuild_waits_until_the_computer_is_unattended(connection, monkeypatch):
    idle = [0.0]
    calls: list[bool] = []

    def reclaim(_connection, _path, may_continue):
        calls.append(may_continue())
        return None if len(calls) == 1 else 5_000_000

    monkeypatch.setattr(web_api_server, "is_worth_reclaiming", lambda _connection: True)
    monkeypatch.setattr(web_api_server, "reclaim_free_space", reclaim)
    monkeypatch.setattr(web_api_server, "seconds_since_input", lambda: idle[0])
    monkeypatch.setattr(web_api_server, "_RECLAIM_RETRY_SECONDS", 0.01)
    work = ("_running_tasks", "_summary_tasks", "_meeting_tasks", "_meeting_recorders")
    work += ("_meeting_import_tasks", "_live_mic_finalizer_tasks")
    controller = types.SimpleNamespace(
        _shutting_down=False, _is_listening=True, _is_stopping=False, **{name: {} for name in work}
    )
    task = asyncio.create_task(web_api_server._reclaim_database_space(controller))
    await asyncio.sleep(0.05)
    idle[0] = 301.0
    await asyncio.sleep(0.05)
    assert not calls
    controller._is_listening = False
    # The first attempt is interrupted, the second one finishes the job.
    await asyncio.wait_for(task, 5)
    assert calls == [True, True]


def test_idle_time_is_available_on_windows():
    assert seconds_since_input() >= 0
