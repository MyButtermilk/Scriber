"""Start-up checks of the meeting folder must not grow with the number of finished meetings."""

from __future__ import annotations

import asyncio
import threading

import pytest

from src import database, web_api, web_api_server
from src.data.meeting_store import MeetingCreate, MeetingStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    database._close_all_connections()
    monkeypatch.setattr(database, "_DB_PATH", tmp_path / "scriber.db")
    database.init_database()
    store = MeetingStore()
    store.initialize()
    yield store
    database._close_all_connections()


def _reconcile(store: MeetingStore, root) -> tuple[dict[str, int], list[str]]:
    statements: list[str] = []
    conn = database._get_connection()
    conn.set_trace_callback(statements.append)
    try:
        return store.reconcile_audio_chunks(root), statements
    finally:
        conn.set_trace_callback(None)


def test_finished_chunks_without_wav_files_are_not_read(store, tmp_path) -> None:
    meeting_id = store.create(MeetingCreate(title="Finished"))["id"]
    root = tmp_path / "meetings"
    (root / meeting_id / "audio").mkdir(parents=True)
    store.add_audio_chunk(
        meeting_id,
        source="system",
        sequence=0,
        relative_path=f"{meeting_id}/audio/system-000000.wav",
        started_at_ms=0,
        ended_at_ms=30_000,
        sha256="0" * 64,
    )

    result, statements = _reconcile(store, root)

    assert result == {"completed": 0, "adopted": 0, "quarantined": 0, "deferred": 0}
    [prepared] = statements
    plan = [row[3] for row in database._get_connection().execute(f"EXPLAIN QUERY PLAN {prepared}")]
    assert plan[0].startswith("SEARCH meeting_audio_chunks USING INTEGER PRIMARY KEY"), plan
    assert any(step.startswith("SCAN meeting_audio_chunks USING COVERING INDEX") for step in plan), plan


def test_a_remaining_wav_file_is_still_compared_with_the_rows(store, tmp_path) -> None:
    meeting_id = store.create(MeetingCreate(title="Unfinished"))["id"]
    root = tmp_path / "meetings"
    audio = root / meeting_id / "audio"
    audio.mkdir(parents=True)
    (audio / "system-000000.wav").write_bytes(b"not audio")
    (audio / "system-000001.partial.wav").write_bytes(b"unfinished")

    result, _ = _reconcile(store, root)

    assert result == {"completed": 0, "adopted": 0, "quarantined": 2, "deferred": 0}
    assert sorted(path.read_bytes() for path in (audio / "quarantine").iterdir()) == [b"not audio", b"unfinished"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_constructor_loads_the_finalizer_only_for_leftovers(store, tmp_path, monkeypatch, interrupted) -> None:
    leftover = tmp_path / "meetings" / ".runtime" / "voice-reprocess" / "interrupted"
    (leftover if interrupted else tmp_path / "meetings").mkdir(parents=True)
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    loaded: list[str] = []
    load = web_api._lazy_export

    def record(name: str):
        loaded.append(name)
        return load(name)

    monkeypatch.setattr(web_api, "_lazy_export", record)
    controller = web_api.ScriberWebController(asyncio.get_running_loop())
    try:
        assert loaded.count("MeetingFinalizer") == int(interrupted)
        assert not leftover.exists()
    finally:
        controller.shutdown()
        controller.close_persistence_stores()


@pytest.mark.asyncio
async def test_background_import_of_the_finalizer_stays_off_the_event_loop(tmp_path, monkeypatch) -> None:
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(web_api, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(
        web_api,
        "_lazy_export",
        lambda name: calls.append((name, threading.current_thread() is threading.main_thread())),
    )

    await web_api_server._prewarm_meeting_finalizer()
    assert calls == []

    (tmp_path / "meetings").mkdir()
    await web_api_server._prewarm_meeting_finalizer()
    assert calls == [("MeetingFinalizer", False)]
