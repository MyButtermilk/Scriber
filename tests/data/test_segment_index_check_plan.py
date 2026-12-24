"""The startup check of the segment search must read rowids in order, not through random ids."""

import pytest

from src import database as db
from src.data.meeting_store import MeetingStore


@pytest.fixture
def database(tmp_path, monkeypatch):
    db._close_all_connections()
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "scriber.db")
    db.init_database()
    MeetingStore().initialize()
    yield db._DB_PATH
    db._close_all_connections()


def _join_plan(conn, run) -> list[str]:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        run()
    finally:
        conn.set_trace_callback(None)
    joins = [sql for sql in statements if "segments_fts_docsize f" in sql]
    assert len(joins) == 1
    return [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + joins[0])]


def _add_segments(conn, count: int = 3) -> None:
    conn.execute(
        """INSERT INTO meetings(id,title,state,live_provider,final_provider,created_at,updated_at)
           VALUES ('m','Meeting','ready','soniox','soniox_async','2026','2026')"""
    )
    conn.executemany(
        """INSERT INTO meeting_segments(id,meeting_id,revision,source,start_ms,end_ms,text,sequence,created_at)
           VALUES (?,'m','live','system',?,?,?,?,'2026')""",
        [(f"{index:x}", index * 10, index * 10 + 5, f"wort{index}", index) for index in range(count)],
    )
    conn.commit()


def test_meeting_startup_check_reads_the_timeline_index(database) -> None:
    conn = db._get_connection()
    _add_segments(conn)
    plan = _join_plan(conn, MeetingStore().initialize)
    assert plan[0] == "SCAN s USING COVERING INDEX idx_meeting_segments_timeline"
    assert len(plan) == 2


def test_meeting_startup_check_still_repairs_a_replaced_row(database) -> None:
    conn = db._get_connection()
    _add_segments(conn)
    # Equal counts, so only the rowid comparison can notice the difference.
    conn.execute("DELETE FROM meeting_segments_fts WHERE rowid=2")
    conn.execute(
        "INSERT INTO meeting_segments_fts(rowid,meeting_id,segment_id,revision,text,speaker_label) "
        "VALUES (99,'m','x','live','fremd','')"
    )
    conn.commit()
    MeetingStore().initialize()
    assert [row[0] for row in conn.execute("SELECT rowid FROM meeting_segments_fts ORDER BY rowid")] == [1, 2, 3]
