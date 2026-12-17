"""Meeting fixtures shared by the store and live-detail tests."""

import pytest

from src import database
from src.data.meeting_store import MeetingStore


@pytest.fixture(scope="session")
def empty_meeting_db(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    """Build the current schema once per worker. Legacy fixtures still start from scratch."""
    path = tmp_path_factory.mktemp("meeting-schema") / "template.db"
    database._close_all_connections()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(database, "_DB_PATH", path)
        try:
            database.init_database()
            MeetingStore().initialize()
            # Flush all committed pages before taking a copy of the main file alone.
            busy, _, _ = database._get_connection().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert not busy
        finally:
            database._close_all_connections()
    return path.read_bytes()


@pytest.fixture
def store(monkeypatch, tmp_path, empty_meeting_db):
    database._close_all_connections()
    path = tmp_path / "meetings.db"
    path.write_bytes(empty_meeting_db)
    monkeypatch.setattr(database, "_DB_PATH", path)
    try:
        yield MeetingStore()
    finally:
        database._close_all_connections()
