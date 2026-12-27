import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from src import database
from src.database import _build_fts_query
from src.summary_html import SUMMARY_VISIBLE_TEXT_VERSION, summary_visible_text


def _search_count(text: str, query: str) -> int:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE transcripts_fts USING fts5(content)")
        conn.execute("INSERT INTO transcripts_fts(content) VALUES (?)", (text,))
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM transcripts_fts WHERE transcripts_fts MATCH ?",
                (_build_fts_query(query),),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def test_fts_query_treats_hyphenated_terms_as_search_text():
    assert _build_fts_query("hello-world") == '"hello-world"*'
    assert _search_count("A hello-world example", "hello-world") == 1


def test_fts_query_preserves_unicode_words():
    assert _build_fts_query("München") == '"münchen"*'
    assert _search_count("Grüße aus München", "München") == 1


def test_punctuation_search_treats_sql_wildcards_as_literal_text(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        for record_id, content in (
            ("percentage", "Margin improved by 10%."),
            ("unrelated", "The next meeting is on Friday."),
        ):
            database.save_transcript(
                {"id": record_id, "title": record_id, "status": "completed", "type": "file", "content": content}
            )

        result = database.search_transcript_metadata("%", transcript_type="file", limit=1)

        assert result["total"] == 1
        assert [item["id"] for item in result["items"]] == ["percentage"]
        assert result["hasMore"] is False
        assert database.search_transcript_metadata("%%")["total"] == 0
    finally:
        database._close_all_connections()


def test_save_transcript_propagates_storage_failure(monkeypatch):
    class _FailingConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(database, "_get_connection", lambda: _FailingConnection())

    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        database.save_transcript({"id": "must-fail"})


def test_progress_writes_preserve_search_without_rewriting_fts(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        record = _summary_record("progress", "<p>VisibleMarker</p>", "html")
        record.update(content="Longneedle " * 5_000, status="processing")
        database.save_transcript(record)
        conn = database._get_connection()
        changes = conn.total_changes
        for index in range(30):
            database.save_transcript({**record, "step": f"Processing {index}%", "duration": str(index)})
        # Only the parent row changes; FTS shadow-table writes are counted too.
        assert conn.total_changes - changes == 30
        assert database.get_transcript("progress")["step"] == "Processing 29%"
        assert database.search_transcript_metadata("Longneedle")["total"] == 1
        assert database.search_transcript_metadata("VisibleMarker")["total"] == 1
        changes = conn.total_changes
        assert database.save_transcript_terminal_transition({**record, "status": "completed"})
        assert conn.total_changes - changes == 1
        assert database.get_transcript("progress")["status"] == "completed"
    finally:
        database._close_all_connections()


@pytest.mark.parametrize("field", ["id", "title", "content", "summary", "channel", "missing"])
def test_unchanged_parent_save_repairs_stale_or_missing_index(monkeypatch, tmp_path, field):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        record = _summary_record("repair", "<p>VisibleMarker</p>", "html")
        record.update(title="TitleMarker", content="ContentMarker", channel="ChannelMarker")
        database.save_transcript(record)
        conn = database._get_connection()
        expected = tuple(conn.execute("SELECT id,title,content,summary,channel FROM transcripts_fts").fetchone())
        if field == "missing":
            conn.execute("DELETE FROM transcripts_fts")
        else:
            conn.execute(f"UPDATE transcripts_fts SET {field} = 'StaleMarker'")
        conn.commit()
        database.save_transcript(record)
        assert (
            tuple(conn.execute("SELECT id,title,content,summary,channel FROM transcripts_fts").fetchone()) == expected
        )
        assert database.search_transcript_metadata("StaleMarker")["total"] == 0
        for token in ("TitleMarker", "ContentMarker", "VisibleMarker", "ChannelMarker"):
            assert database.search_transcript_metadata(token)["total"] == 1
    finally:
        database._close_all_connections()


def test_summary_projection_changes_and_storage_failures_remain_atomic(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        record = _summary_record("summary-write", '<p title="HiddenMarker">VisibleMarker</p>', "html")
        database.save_transcript(record)
        conn = database._get_connection()
        changes = conn.total_changes
        assert database.update_transcript_summary(record["id"], "<section><p>VisibleMarker</p></section>")
        assert conn.total_changes - changes == 1  # same visible projection
        assert database.update_transcript_summary_state(record["id"], status="completed", summary="<p>NewMarker</p>")
        assert database.search_transcript_metadata("NewMarker")["total"] == 1
        assert database.search_transcript_metadata("VisibleMarker")["total"] == 0
        database.save_transcript({**record, "summaryFormat": "markdown"})
        assert database.search_transcript_metadata("HiddenMarker")["total"] == 1

        def fail(*_args):
            raise ValueError("projection unavailable")

        conn.create_function("scriber_summary_text", 2, fail)
        with pytest.raises(sqlite3.OperationalError):
            database.save_transcript({**record, "content": "UncommittedMarker"})
        assert database.get_transcript(record["id"])["content"] != "UncommittedMarker"
        assert database.search_transcript_metadata("UncommittedMarker")["total"] == 0
    finally:
        database._close_all_connections()


def test_punctuation_search_reuses_indexed_visible_text_and_falls_back_for_missing_rows(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        for record_id, summary in (
            ("visible", "<p>Margin 10% &amp; growth</p>"),
            ("hidden", '<p title="10%">No marker</p><script>10%</script>'),
        ):
            database.save_transcript(
                {
                    "id": record_id,
                    "title": record_id,
                    "type": "file",
                    "status": "completed",
                    "summary": summary,
                    "summaryFormat": "html",
                }
            )
        conn = database._get_connection()
        projections = []

        def project(value, summary_format):
            projections.append(value)
            return database.summary_visible_text(value, summary_format)

        conn.create_function("scriber_summary_text", 2, project, deterministic=True)
        result = database.search_transcript_metadata("%", transcript_type="file", limit=1)
        assert [item["id"] for item in result["items"]] == ["visible"]
        assert result["total"] == 1
        assert projections == []  # no HTML parser calls on the read path
        conn.execute("DELETE FROM transcripts_fts WHERE id = 'visible'")
        conn.commit()
        assert database.search_transcript_metadata("%", transcript_type="file", limit=1) == result
        assert len(projections) == 1  # one pass for page and count, only for the missing row
        projections.clear()
        past_end = database.search_transcript_metadata("%", transcript_type="file", offset=2)
        assert past_end["total"] == 1 and past_end["items"] == []
        assert len(projections) == 1
    finally:
        database._close_all_connections()


def test_history_indexes_migrate_once_and_bound_tied_timestamp_pagination(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        conn = database._get_connection()
        for name, columns in (
            ("idx_transcripts_created_at", "created_at DESC"),
            ("idx_transcripts_type_created_at", "type, created_at DESC"),
        ):
            conn.execute(f"DROP INDEX {name}")
            conn.execute(f"CREATE INDEX {name} ON transcripts({columns})")
        conn.executemany(
            "INSERT INTO transcripts(id,title,date,duration,status,type,language,created_at,updated_at) "
            "VALUES (?,?, '', '', ?, 'mic', 'en', '2026-10-05', '2026-10-05')",
            [(f"row-{i:05}", f"Row {i}", "recording" if i % 5 == 0 else "completed") for i in range(5_000)],
        )
        database._ensure_history_indexes(conn)
        statements = []
        conn.set_trace_callback(statements.append)
        database._ensure_history_indexes(conn)
        conn.set_trace_callback(None)
        assert not any(statement.startswith(("DROP", "CREATE")) for statement in statements)
        ticks = 0

        def progress():
            nonlocal ticks
            ticks += 1
            return 0

        conn.set_progress_handler(progress, 100)
        page = database.load_transcript_metadata_page(transcript_type="mic", limit=50, offset=10)
        conn.set_progress_handler(None, 0)
        expected = [f"row-{i:05}" for i in reversed(range(5_000)) if i % 5 != 0]
        assert page["total"] == len(expected)
        assert [item["id"] for item in page["items"]] == expected[10:60]
        # SQLite VM steps, not elapsed time: count stays linear but the page
        # must not sort all 4,000 completed rows sharing an import timestamp.
        # Measured on SQLite 3.53: ~55k after migration vs ~229k before.
        assert ticks < 600, f"{ticks * 100} VM steps exceeded the 60,000-step budget"
        plan = [
            row[3]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM transcripts WHERE type = 'mic' "
                "AND status NOT IN ('processing','recording') ORDER BY created_at DESC, id DESC LIMIT 50"
            )
        ]
        assert not any("TEMP B-TREE" in step for step in plan)
        assert any("COVERING INDEX" in step for step in plan)
    finally:
        database._close_all_connections()


def test_terminal_transcript_transition_preserves_first_terminal_winner(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    processing = {
        "id": "terminal-winner",
        "title": "Before",
        "date": "Today",
        "duration": "00:10",
        "status": "processing",
        "type": "youtube",
        "language": "de",
        "step": "Transcribing...",
        "content": "durable partial content",
        "createdAt": "2026-08-15T00:00:00",
        "updatedAt": "2026-08-15T00:00:00",
    }
    completed = {
        **processing,
        "status": "completed",
        "step": "Completed",
        "content": "authoritative completed content",
        "updatedAt": "2026-08-15T00:01:00",
    }

    try:
        database.init_database()
        database.save_transcript(processing)

        assert database.save_transcript_terminal_transition(completed) is True
        assert (
            database.save_transcript_terminal_transition(
                {
                    **completed,
                    "content": "late same-status overwrite",
                    "updatedAt": "2026-08-15T00:02:00",
                }
            )
            is True
        )
        assert (
            database.save_transcript_terminal_transition(
                {
                    **completed,
                    "status": "stopped",
                    "step": "Stopped by user",
                    "content": "late cancellation overwrite",
                }
            )
            is False
        )

        persisted = database.get_transcript(processing["id"])
        assert persisted is not None
        assert persisted["status"] == "completed"
        assert persisted["step"] == "Completed"
        assert persisted["content"] == "authoritative completed content"
        assert persisted["updatedAt"] == "2026-08-15T00:01:00"
    finally:
        database._close_all_connections()


def test_search_results_include_summary_lifecycle_metadata(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        database.save_transcript(
            {
                "id": "summary-failed",
                "title": "München review",
                "date": "Today",
                "duration": "00:10",
                "status": "completed",
                "type": "file",
                "language": "de",
                "content": "Grüße aus München",
                "createdAt": "2026-07-10T00:00:00",
                "updatedAt": "2026-07-10T00:00:00",
            }
        )
        assert database.update_transcript_summary_state(
            "summary-failed",
            status="failed",
            error="provider unavailable",
            step="Summary failed",
        )

        result = database.search_transcript_metadata("München")

        assert result["total"] == 1
        assert result["items"][0]["summaryStatus"] == "failed"
        assert result["items"][0]["summaryError"] == "provider unavailable"
        assert result["items"][0]["summaryUpdatedAt"]
        assert database.get_transcript("summary-failed")["step"] == "Summary failed"
    finally:
        database._close_all_connections()


def test_database_mutations_report_missing_transcripts(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()

        assert database.delete_transcript("missing") is False
        assert database.update_transcript_summary("missing", "summary") is False
        assert database.update_transcript_summary_state("missing", status="failed") is False
    finally:
        database._close_all_connections()


def test_database_cleanup_reopens_connections_owned_by_worker_threads(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")

    def worker_connection() -> sqlite3.Connection:
        conn = database._get_connection()
        assert conn.execute("SELECT 1").fetchone()[0] == 1
        return conn

    try:
        database.init_database()
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(worker_connection).result(timeout=2.0)
            database._close_all_connections()
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                first.execute("SELECT 1")
            second = executor.submit(worker_connection).result(timeout=2.0)
            assert second is not first
    finally:
        database._close_all_connections()


def test_metadata_page_filters_incomplete_rows_and_paginates_in_sql(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")

    def _record(record_id: str, *, created_at: str, status: str, transcript_type: str) -> dict:
        return {
            "id": record_id,
            "title": record_id,
            "date": "Today",
            "duration": "00:10",
            "status": status,
            "type": transcript_type,
            "language": "de",
            "content": f"content {record_id}",
            "createdAt": created_at,
            "updatedAt": created_at,
        }

    try:
        database.init_database()
        database.save_transcript(
            _record("mic-old", created_at="2026-01-01T00:00:00", status="completed", transcript_type="mic")
        )
        database.save_transcript(
            _record("file", created_at="2026-01-02T00:00:00", status="completed", transcript_type="file")
        )
        database.save_transcript(
            _record("mic-new", created_at="2026-01-03T00:00:00", status="completed", transcript_type="mic")
        )
        database.save_transcript(
            _record("mic-active", created_at="2026-01-04T00:00:00", status="processing", transcript_type="mic")
        )

        first = database.load_transcript_metadata_page(transcript_type="mic", limit=1)
        second = database.load_transcript_metadata_page(transcript_type="mic", offset=1, limit=1)
        count_only = database.load_transcript_metadata_page(transcript_type="mic", limit=0)
        with_incomplete = database.load_transcript_metadata_page(
            transcript_type="mic",
            limit=10,
            include_incomplete=True,
        )
        without_active_duplicate = database.load_transcript_metadata_page(
            transcript_type="mic",
            limit=10,
            include_incomplete=True,
            exclude_ids=("mic-active",),
        )
        indexes = {row[1] for row in database._get_connection().execute("PRAGMA index_list(transcripts)").fetchall()}

        assert first["total"] == 2
        assert first["items"][0]["id"] == "mic-new"
        assert first["hasMore"] is True
        assert second["items"][0]["id"] == "mic-old"
        assert second["hasMore"] is False
        assert count_only["items"] == []
        assert count_only["total"] == 2
        assert [item["id"] for item in with_incomplete["items"]] == [
            "mic-active",
            "mic-new",
            "mic-old",
        ]
        assert without_active_duplicate["total"] == 2
        assert all(item["id"] != "mic-active" for item in without_active_duplicate["items"])
        assert "idx_transcripts_type_created_at" in indexes
    finally:
        database._close_all_connections()


def test_transcript_upsert_keeps_rowid_stable(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    record = {
        "id": "stable-row",
        "title": "Before",
        "date": "Today",
        "duration": "00:10",
        "status": "completed",
        "type": "mic",
        "language": "de",
        "content": "before",
        "createdAt": "2026-01-01T00:00:00",
        "updatedAt": "2026-01-01T00:00:00",
    }
    try:
        database.init_database()
        database.save_transcript(record)
        first_rowid = (
            database._get_connection()
            .execute("SELECT rowid FROM transcripts WHERE id = ?", (record["id"],))
            .fetchone()[0]
        )

        record.update({"title": "After", "content": "after"})
        database.save_transcript(record)
        second_rowid = (
            database._get_connection()
            .execute("SELECT rowid FROM transcripts WHERE id = ?", (record["id"],))
            .fetchone()[0]
        )

        assert second_rowid == first_rowid
        assert database.get_transcript(record["id"])["title"] == "After"
        assert database.search_transcript_metadata("after")["total"] == 1
    finally:
        database._close_all_connections()


def test_database_init_repairs_equal_count_fts_rowid_corruption(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    record = {
        "id": "repair-fts",
        "title": "Repairable index",
        "date": "Today",
        "duration": "00:10",
        "status": "completed",
        "type": "mic",
        "language": "en",
        "content": "unique repair needle",
        "createdAt": "2026-01-01T00:00:00",
        "updatedAt": "2026-01-01T00:00:00",
    }
    try:
        database.init_database()
        database.save_transcript(record)
        conn = database._get_connection()
        rowid = conn.execute(
            "SELECT rowid FROM transcripts WHERE id = ?",
            (record["id"],),
        ).fetchone()[0]
        conn.execute("DELETE FROM transcripts_fts WHERE id = ?", (record["id"],))
        conn.execute(
            "INSERT INTO transcripts_fts(rowid, id, title, content, summary, channel) VALUES (?, ?, ?, ?, '', '')",
            (rowid + 1000, "orphan", "orphan", "wrong content"),
        )
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM transcripts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM transcripts_fts").fetchone()[0] == 1
        assert database.search_transcript_metadata("needle")["total"] == 0

        database.init_database()

        result = database.search_transcript_metadata("needle")
        assert result["total"] == 1
        assert result["items"][0]["id"] == record["id"]
    finally:
        database._close_all_connections()


def test_fts_indexed_mutations_preserve_search_after_repair_delete_and_restore(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        record = _summary_record("changed", "Initial summary", "markdown")
        database.save_transcript({**record, "content": "Beforecontent"})
        database.save_transcript({**record, "id": "other", "content": "Unrelatedcontent"})
        conn = database._get_connection()
        # Simulate a legacy index before initialization repairs its rowid mapping.
        conn.execute("UPDATE transcripts_fts SET rowid=rowid+1000 WHERE id='changed'")
        conn.commit()
        database.init_database()

        statements = []
        conn.set_trace_callback(statements.append)
        database.save_transcript({**record, "content": "Aftercontent"})
        assert database.search_transcript_metadata("Beforecontent")["total"] == 0
        assert database.search_transcript_metadata("Aftercontent")["total"] == 1
        assert database.update_transcript_summary("changed", "<p>Freshsummary</p>")
        assert database.search_transcript_metadata("Freshsummary")["total"] == 1
        assert database.delete_transcript("changed")
        assert database.search_transcript_metadata("Freshsummary")["total"] == 0
        assert database.search_transcript_metadata("Aftercontent")["total"] == 0
        assert not database.delete_transcript("changed")
        database.save_transcript({**record, "content": "Restoredcontent"})
        assert database.search_transcript_metadata("Restoredcontent")["total"] == 1
        assert database.search_transcript_metadata("Unrelatedcontent")["total"] == 1
        conn.set_trace_callback(None)
        deletions = [sql for sql in statements if sql.startswith("DELETE FROM transcripts_fts WHERE")]
        assert deletions
        for deletion in deletions:
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + deletion)]
            assert any("INDEX 0:=" in step for step in plan), plan
            assert any("SEARCH transcripts USING COVERING INDEX" in step for step in plan), plan
    finally:
        database._close_all_connections()


def test_metadata_page_order_is_stable_when_timestamps_match(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        for record_id in ("same-a", "same-b"):
            database.save_transcript(
                {
                    "id": record_id,
                    "title": record_id,
                    "date": "Today",
                    "duration": "00:10",
                    "status": "completed",
                    "type": "mic",
                    "language": "en",
                    "content": "same timestamp",
                    "createdAt": "2026-01-01T00:00:00",
                    "updatedAt": "2026-01-01T00:00:00",
                }
            )

        first = database.load_transcript_metadata_page(limit=1)
        second = database.load_transcript_metadata_page(offset=1, limit=1)

        assert [first["items"][0]["id"], second["items"][0]["id"]] == [
            "same-b",
            "same-a",
        ]
    finally:
        database._close_all_connections()


def test_transcript_views_share_fields_without_loading_bodies_in_history(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        record = _summary_record("history", "<p>Unique body</p>", "html")
        record.update(
            sourceUrl="https://example.org",
            channel="Scriber",
            thumbnailUrl="cover",
            step="Completed",
            preview="Short preview",
            mediaError="",
            summaryStatus="failed",
            summaryError="timeout",
            summaryUpdatedAt="yesterday",
        )
        database.save_transcript(record)
        assert database.get_transcript(record["id"]) == record
        meta = {**record, "content": "", "summary": "", "_previewText": record["preview"]}
        assert database.load_transcript_metadata_page()["items"] == [meta]
        del meta["preview"]
        assert database.search_transcript_metadata("Unique")["items"] == [meta]
    finally:
        database._close_all_connections()


@pytest.mark.parametrize("query", ["needle", "%"])
def test_search_uses_one_match_pass_even_for_empty_pages(monkeypatch, tmp_path, query):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        for i in range(3):
            database.save_transcript(_summary_record(str(i), "needle 50%", "markdown"))
        statements = []
        database._get_connection().set_trace_callback(statements.append)
        for offset, limit, ids in [(0, 2, ["2", "1"]), (2, 2, ["0"]), (3, 5, []), (10, 5, []), (0, 0, [])]:
            statements.clear()
            page = database.search_transcript_metadata(query, offset=offset, limit=limit)
            assert page["total"] == 3 and [item["id"] for item in page["items"]] == ids
            assert page["hasMore"] == (offset + len(ids) < 3)
            # FTS5's own internal SQL is prefixed with "--" in SQLite's trace.
            reads = [sql for sql in statements if not sql.startswith("--")]
            assert len(reads) == 1
            if limit == 0:
                assert "bm25(" not in reads[0].lower()
    finally:
        database._close_all_connections()


def test_existing_transcript_ids_chunks_large_input(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    transcript_ids = [f"bulk-{index:04d}" for index in range(1200)]
    try:
        database.init_database()
        conn = database._get_connection()
        conn.executemany(
            """
            INSERT INTO transcripts
                (id, title, date, duration, status, type, language, created_at, updated_at)
            VALUES (?, ?, 'Today', '00:01', 'completed', 'file', 'en', ?, ?)
            """,
            (
                (transcript_id, transcript_id, "2026-01-01T00:00:00", "2026-01-01T00:00:00")
                for transcript_id in transcript_ids
            ),
        )
        conn.commit()

        assert database.existing_transcript_ids([*transcript_ids, "bulk-0001", "missing"]) == set(transcript_ids)
    finally:
        database._close_all_connections()


def _summary_record(record_id: str, summary: str, summary_format: str) -> dict:
    return {
        "id": record_id,
        "title": record_id,
        "date": "Today",
        "duration": "00:10",
        "status": "completed",
        "type": "file",
        "language": "en",
        "content": "transcript body",
        "summary": summary,
        "summaryFormat": summary_format,
        "summaryStatus": "completed",
        "createdAt": "2026-07-16T00:00:00",
        "updatedAt": "2026-07-16T00:00:00",
    }


def test_summary_format_roundtrip_and_fts_indexes_visible_html_only(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        database.save_transcript(
            _summary_record(
                "html-summary",
                "<section><h2>Quantum overview</h2><p>Needle finding</p></section>",
                "html",
            )
        )
        persisted = database.get_transcript("html-summary")
        assert persisted["summaryFormat"] == "html"
        assert database.search_transcript_metadata("Needle")["total"] == 1
        assert database.search_transcript_metadata("section")["total"] == 0

        assert database.update_transcript_summary(
            "html-summary",
            "<section><h2>Updated</h2><p>Fresh detail</p></section>",
        )
        assert database.get_transcript("html-summary")["summaryFormat"] == "html"
        assert database.search_transcript_metadata("Fresh")["total"] == 1
    finally:
        database._close_all_connections()


def test_database_adds_separate_media_error_without_rewriting_old_speech(monkeypatch, tmp_path):
    database._close_all_connections()
    path = tmp_path / "transcripts.db"
    monkeypatch.setattr(database, "_DB_PATH", path)
    speech = "[Error] is part of this speech."
    try:
        database.init_database()
        record = {"id": "older", "title": "Interview", "status": "failed", "type": "file", "content": speech}
        database.save_transcript(record)
        database._close_all_connections()
        with sqlite3.connect(path) as conn:
            conn.execute("DROP INDEX idx_transcripts_metadata")
            conn.execute("ALTER TABLE transcripts DROP COLUMN media_error")
        database.init_database()
        item = database.get_transcript("older")
        assert item["mediaError"] == "" and item["content"] == speech

        database.save_transcript({**record, "mediaError": "YouTube download timed out."})
        assert database.get_transcript("older")["mediaError"] == "YouTube download timed out."
        assert database.search_transcript_metadata("speech")["items"][0]["mediaError"] == "YouTube download timed out."
        assert database.search_transcript_metadata("download")["total"] == 0
        database.save_transcript({**database.get_transcript("older"), "status": "processing"})
        assert database.get_transcript("older")["mediaError"] == ""
    finally:
        database._close_all_connections()


def test_database_migrates_existing_nonempty_summary_to_markdown(monkeypatch, tmp_path):
    database._close_all_connections()
    db_path = tmp_path / "transcripts.db"
    monkeypatch.setattr(database, "_DB_PATH", db_path)
    try:
        database.init_database()
        database.save_transcript(_summary_record("legacy", "## Legacy summary", "markdown"))
        database._close_all_connections()
        with sqlite3.connect(db_path) as conn:
            conn.execute("DROP INDEX idx_transcripts_legacy_summary_format")
            conn.execute("DROP INDEX idx_transcripts_metadata")
            conn.execute("ALTER TABLE transcripts DROP COLUMN summary_format")

        database.init_database()

        assert database.get_transcript("legacy")["summaryFormat"] == "markdown"
    finally:
        database._close_all_connections()


def test_database_init_repairs_equal_count_fts_summary_projection(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        html = "<section><h2>Repair heading</h2><p>Visible repair term</p></section>"
        database.save_transcript(_summary_record("repair-html", html, "html"))
        conn = database._get_connection()
        conn.execute(
            "UPDATE transcripts_fts SET summary = ? WHERE id = ?",
            (html, "repair-html"),
        )
        # An older version wrote this index with another projection.
        conn.execute("DELETE FROM search_index_metadata")
        conn.commit()
        assert database.search_transcript_metadata("section")["total"] == 1

        database.init_database()

        assert database.search_transcript_metadata("section")["total"] == 0
        assert database.search_transcript_metadata("Visible")["total"] == 1

        # Once checked, a normal start does not parse every summary again.
        monkeypatch.setattr(database, "summary_visible_text", lambda *_: pytest.fail("summary parsed at startup"))
        database._close_all_connections()
        database.init_database()
    finally:
        database._close_all_connections()


def test_summary_state_failure_preserves_existing_format(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        database.init_database()
        database.save_transcript(_summary_record("preserve-format", "## Legacy", "markdown"))
        assert database.update_transcript_summary_state(
            "preserve-format",
            status="failed",
            error="provider unavailable",
        )
        persisted = database.get_transcript("preserve-format")
        assert persisted["summary"] == "## Legacy"
        assert persisted["summaryFormat"] == "markdown"
    finally:
        database._close_all_connections()


def test_summary_projection_change_needs_a_new_version():
    # If this output changes on purpose, increase SUMMARY_VISIBLE_TEXT_VERSION.
    html = "<section><h2>Plan &amp; Kosten</h2><ul><li>Erstens</li><li>Zweitens</li></ul></section>"
    projection = (summary_visible_text(html, "html"), summary_visible_text("## Plan\n\n- **Erstens**", "markdown"))
    assert (SUMMARY_VISIBLE_TEXT_VERSION, projection) == ("1", ("Plan & Kosten\nErstens\nZweitens", "Plan\nErstens"))


@pytest.fixture
def startup_db(monkeypatch, tmp_path):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    database.init_database()
    yield tmp_path / "transcripts.db"
    database._close_all_connections()


def _save(record_id: str, **fields) -> None:
    record = {"id": record_id, "title": record_id, "status": "completed", "type": "file", "content": record_id}
    database.save_transcript({**record, **fields})


def test_underscore_is_literal_in_punctuation_only_search(startup_db):
    _save("pair", content="Rabatt 20_%")
    _save("percent", content="Rabatt 20%")
    _save("word", content="München_Süd")
    _save("hidden", summary='<p title="_%">Text</p><script>_%</script>', summaryFormat="html")

    assert {row["id"] for row in database.search_transcript_metadata("_")["items"]} == {"pair", "word"}
    assert [row["id"] for row in database.search_transcript_metadata("_%")["items"]] == ["pair"]
    assert _build_fts_query("München_Sü") == '"münchen_sü"*'
    assert [row["id"] for row in database.search_transcript_metadata("München_Sü")["items"]] == ["word"]


@pytest.mark.parametrize(("encoding", "text"), [("UTF-16le", "\u2501\u0100"), ("UTF-16be", "\u0100\u2501")])
def test_literal_search_respects_utf16_character_boundaries(monkeypatch, tmp_path, encoding, text):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "transcripts.db")
    try:
        conn = database._get_connection()
        conn.execute(f"PRAGMA encoding = '{encoding}'")
        database.init_database()
        assert conn.execute("PRAGMA encoding").fetchone()[0] == encoding
        # The bytes of "%" straddle two unrelated UTF-16 code units.
        assert "%".encode(encoding) in text.encode(encoding)
        _save("other", content=text)
        _save("match", content="10%")
        assert [row["id"] for row in database.search_transcript_metadata("%")["items"]] == ["match"]
    finally:
        database._close_all_connections()


def test_literal_search_reads_visible_fields_without_one_sql_statement_per_entry(startup_db):
    for field in ("title", "content", "summary", "channel"):
        _save(field, createdAt="2026-12-01", **{field: "Text ★!"})
    _save("hidden", summary='<p title="★!">Text</p><script>★!</script>', summaryFormat="html")
    _save("other", type="mic", content="★!")
    conn = database._get_connection()
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        page = database.search_transcript_metadata("★!", transcript_type="file", limit=2, offset=1)
    finally:
        conn.set_trace_callback(None)

    assert [row["id"] for row in page["items"]] == ["summary", "content"]
    assert page["total"] == 4 and page["hasMore"]
    # A virtual-table rowid lookup issues an extra SELECT for each document.
    assert len(statements) == 1

    with conn:
        conn.execute("UPDATE transcripts_fts SET id = 'foreign', summary = '' WHERE id = 'summary'")
        conn.execute("UPDATE transcripts_fts SET id = 'stale', content = '★!' WHERE id = 'hidden'")
    assert database.search_transcript_metadata("★!", transcript_type="file", limit=2, offset=1) == page


def test_missing_metadata_key_does_not_hide_the_rest_of_a_search_page(startup_db):
    for index in range(3):
        _save(str(index), content="50%", createdAt=f"2026-12-0{index + 1}")
    # SQLite accepts NULL in a legacy TEXT PRIMARY KEY. It cannot join back
    # to the metadata, but the next valid hit must still be returned.
    with database._get_connection() as conn:
        conn.execute("UPDATE transcripts SET id = NULL WHERE id = '1'")

    page = database.search_transcript_metadata("%", offset=1)
    assert [row["id"] for row in page["items"]] == ["0"]


def test_startup_does_not_scan_the_transcript_table(startup_db):
    for index in range(20):
        _save(f"record-{index}")
    conn = database._get_connection()
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        database.init_database()
    finally:
        conn.set_trace_callback(None)

    scans = []
    for statement in statements:
        if statement.lstrip().split(None, 1)[0].upper() not in {"SELECT", "UPDATE", "DELETE", "INSERT"}:
            continue
        for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}"):
            detail = str(row[-1])
            if detail in {"SCAN transcripts", "SCAN t"}:
                scans.append((detail, statement))
    assert scans == []


def test_startup_still_upgrades_summaries_of_older_versions(startup_db):
    _save("old", summary="Old summary")
    _save("plain")
    conn = database._get_connection()
    with conn:
        conn.execute("UPDATE transcripts SET summary_format = '', summary_status = 'idle' WHERE id = 'old'")

    database.init_database()

    row = conn.execute("SELECT summary_format, summary_status FROM transcripts WHERE id = 'old'").fetchone()
    assert row["summary_format"] != ""
    assert row["summary_status"] == "completed"
    assert conn.execute("SELECT summary_status FROM transcripts WHERE id = 'plain'").fetchone()[0] == "idle"


def test_search_index_check_repairs_swapped_ids_that_startup_skips(startup_db):
    _save("first")
    _save("second")
    assert database.verify_search_index() is False
    conn = database._get_connection()
    with conn:
        conn.execute("UPDATE transcripts_fts SET id = 'foreign', content = 'foreign' WHERE id = 'second'")

    assert database.verify_search_index() is True

    assert [item["id"] for item in database.search_transcript_metadata("second")["items"]] == ["second"]
    assert database.verify_search_index() is False


def test_interrupted_imports_exclude_ordinary_history(startup_db):
    _save("queued-file", status="processing", step="Queued")
    _save("queued-youtube", type="youtube", status="processing", step="Queued (2 ahead)")
    _save("half-deleted", status="stopped", step="Deleting")
    _save("completed", step="Completed")
    _save("transcribing", status="processing", step="Transcribing")
    _save("dictation", type="mic", status="processing", step="Queued")

    found = {item["id"] for item in database.load_interrupted_imports()}

    assert found == {"queued-file", "queued-youtube", "half-deleted"}


@pytest.mark.parametrize(
    "read",
    [
        lambda: database.load_transcript_metadata_page(transcript_type="file", limit=2),
        lambda: database.search_transcript_metadata("needle", limit=2),
        lambda: database.search_transcript_metadata("ne", transcript_type="file", limit=2),
    ],
    ids=["history", "search", "typed-search"],
)
def test_lists_read_no_transcript_bodies(startup_db, read):
    for index in range(5):
        _save(f"record-{index}", content="needle " * 5_000, step="Completed")
    conn = database._get_connection()
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        page = read()
    finally:
        conn.set_trace_callback(None)

    assert page["total"] == 5 and len(page["items"]) == 2
    plan = [
        str(row[-1])
        for statement in statements
        if "transcripts t" in statement
        for row in conn.execute(f"EXPLAIN QUERY PLAN {statement}")
    ]
    # List columns follow the body in the table. Reaching them there costs one read
    # per 4 KB of transcript, so a new list column belongs in the index as well.
    assert any("COVERING INDEX idx_transcripts_metadata" in step for step in plan)
    assert [step for step in plan if step.startswith(("SCAN t ", "SEARCH t ")) and "COVERING INDEX" not in step] == []


def test_search_orders_by_rank_then_newest_across_types(startup_db):
    _save("weak", type="mic", content="needle " + "filler " * 200, createdAt="2026-12-03")
    _save("old", type="youtube", content="needle", createdAt="2026-12-01")
    _save("new", type="file", content="needle", createdAt="2026-12-02")

    first = database.search_transcript_metadata("needle", limit=2)
    second = database.search_transcript_metadata("needle", offset=2, limit=2)

    assert [item["id"] for item in first["items"] + second["items"]] == ["new", "old", "weak"]
    assert (first["total"], first["hasMore"], second["total"], second["hasMore"]) == (3, True, 3, False)
    assert set(first["items"][0]) == set(database.load_transcript_metadata_page()["items"][0]) - {"preview"}
