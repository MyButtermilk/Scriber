"""Deleting a transcript segment must not read the edits and voice samples of all meetings."""

import pytest

from src import database as db
from src.data.meeting_store import MeetingStore


@pytest.fixture
def conn(tmp_path, monkeypatch):
    db._close_all_connections()
    monkeypatch.setattr(db, "_DB_PATH", tmp_path / "scriber.db")
    db.init_database()
    MeetingStore().initialize()
    yield db._get_connection()
    db._close_all_connections()


def test_every_reference_to_a_segment_can_use_an_index(conn) -> None:
    tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
    references = [
        (table, key["from"])
        for table in tables
        for key in conn.execute(f"PRAGMA foreign_key_list({table})")
        if key["table"] == "meeting_segments"
    ]
    assert sorted(references) == [
        ("meeting_segment_edits", "segment_id"),
        ("speaker_profile_observations", "segment_id"),
    ]
    for table, column in references:
        # The lookup SQLite performs itself for ON DELETE CASCADE and SET NULL.
        plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN SELECT * FROM {table} WHERE {column}=?", ("s",))]
        assert len(plan) == 1 and plan[0].startswith(f"SEARCH {table} USING INDEX"), plan


def test_deleting_segments_does_not_step_through_unrelated_rows(conn) -> None:
    conn.executemany(
        """INSERT INTO meetings(id,title,state,live_provider,final_provider,created_at,updated_at)
           VALUES (?,'Meeting','ready','soniox','soniox_async','2026','2026')""",
        [("old",), ("new",)],
    )
    conn.executemany(
        """INSERT INTO meeting_segments(id,meeting_id,revision,source,start_ms,end_ms,text,sequence,created_at)
           VALUES (?,?,'canonical','system',?,?,'wort',?,'2026')""",
        [(f"{meeting}{n}", meeting, n, n, n) for meeting in ("old", "new") for n in range(20)],
    )
    conn.executemany(
        """INSERT INTO meeting_segment_edits(id,meeting_id,segment_id,edit_version,previous_text,text,created_at)
           VALUES (?,'old',?,?,'a','b','2026')""",
        [(f"e{n}", f"old{n % 20}", n) for n in range(2000)],
    )
    conn.commit()

    def instructions() -> int:
        steps = 0

        def count() -> int:
            nonlocal steps
            steps += 1
            return 0

        conn.set_progress_handler(count, 100)
        try:
            conn.execute("DELETE FROM meeting_segments WHERE meeting_id='new'")
        finally:
            conn.set_progress_handler(None, 0)
            conn.rollback()
        return steps * 100

    with_history = instructions()
    conn.execute("DELETE FROM meeting_segment_edits")
    conn.commit()
    # Virtual machine steps are deterministic. A scan would add 2,000 rows to each
    # of the 20 deletions.
    assert with_history < instructions() + 2_000
