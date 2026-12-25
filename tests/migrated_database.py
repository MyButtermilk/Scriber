"""Give tests that open their own database the current schema without migrating it."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def migrated_database(monkeypatch, empty_controller_db):
    """The first ``init_database`` on a new path starts from the worker's prepared copy."""
    from src import database

    initialize = database.init_database

    def init_database() -> None:
        path = Path(database._DB_PATH)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(empty_controller_db)
        initialize()

    monkeypatch.setattr(database, "init_database", init_database)
