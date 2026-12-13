"""Persisted singleton ownership for native audio capture.

The asyncio admission lock in :mod:`src.web_api` serializes one controller.
This store closes the remaining cross-controller/process race with an expiring
SQLite lease.  It deliberately stores only opaque workflow identifiers; native
endpoint IDs and audio metadata never cross this boundary.
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src import database
from src.runtime.sqlite_guard import ThreadLocalSQLiteStore

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_RESOURCE = "native_audio"
_GENERATION_TABLE = "audio_admission_generations"
_CLAIM_MATCH = "resource=? AND owner_kind=? AND owner_id=? AND controller_id=? AND state_version=?"


class AudioAdmissionStoreError(RuntimeError):
    pass


class AudioAdmissionConflict(AudioAdmissionStoreError):
    def __init__(self, active: AudioAdmissionClaim) -> None:
        super().__init__(f"Native audio is owned by {active.owner_kind}.")
        self.active = active


@dataclass(frozen=True)
class AudioAdmissionClaim:
    owner_kind: str
    owner_id: str
    controller_id: str
    state_version: int
    lease_expires_at: str
    updated_at: str

    def identity(self) -> tuple[str, str, str, str, int]:
        return _RESOURCE, self.owner_kind, self.owner_id, self.controller_id, self.state_version

    def expired(self, now: datetime) -> bool:
        expiry = _parse_iso(self.lease_expires_at)
        return expiry is None or expiry <= now


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _safe(value: str, *, field: str) -> str:
    clean = str(value or "").strip()
    if not _SAFE_VALUE.fullmatch(clean):
        raise ValueError(f"{field} must be an opaque safe identifier.")
    return clean


def _lease_expiry(now: datetime, ttl_seconds: float) -> str:
    ttl = float(ttl_seconds)
    if not 5.0 <= ttl <= 86_400.0:
        raise ValueError("ttl_seconds must be between 5 and 86400 seconds.")
    return _iso(now + timedelta(seconds=ttl))


class AudioAdmissionStore(ThreadLocalSQLiteStore):
    def __init__(
        self,
        db_path: Path | None = None,
        *,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        super().__init__(Path(db_path or database._DB_PATH), foreign_keys=True, timeout=10.0)
        self._now = now

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def initialize(self) -> None:
        with contextlib.closing(self), self._write() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS audio_admission_claims (
                    resource TEXT PRIMARY KEY,
                    owner_kind TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    controller_id TEXT NOT NULL,
                    state_version INTEGER NOT NULL CHECK(state_version >= 1),
                    lease_expires_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {_GENERATION_TABLE} (
                    resource TEXT PRIMARY KEY,
                    last_generation INTEGER NOT NULL CHECK(last_generation >= 0)
                )
                """
            )
            current = conn.execute(
                "SELECT state_version FROM audio_admission_claims WHERE resource=?",
                (_RESOURCE,),
            ).fetchone()
            current_generation = int(current["state_version"]) if current is not None else 0
            conn.execute(
                f"""
                INSERT INTO {_GENERATION_TABLE} (resource,last_generation)
                VALUES (?,?)
                ON CONFLICT(resource) DO UPDATE SET
                    last_generation=MAX(last_generation,excluded.last_generation)
                """,
                (_RESOURCE, current_generation),
            )

    @staticmethod
    def _next_generation(conn: sqlite3.Connection, *, floor: int = 0) -> int:
        row = conn.execute(
            f"""UPDATE {_GENERATION_TABLE} SET last_generation=MAX(last_generation,?) + 1
                WHERE resource=? RETURNING last_generation""",
            (floor, _RESOURCE),
        ).fetchone()
        if row is None:
            raise AudioAdmissionStoreError("Native audio admission store is not initialized.")
        return int(row["last_generation"])

    @staticmethod
    def _from_row(row: sqlite3.Row) -> AudioAdmissionClaim:
        return AudioAdmissionClaim(
            owner_kind=str(row["owner_kind"]),
            owner_id=str(row["owner_id"]),
            controller_id=str(row["controller_id"]),
            state_version=int(row["state_version"]),
            lease_expires_at=str(row["lease_expires_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _current(self, conn: sqlite3.Connection) -> AudioAdmissionClaim | None:
        row = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
        return self._from_row(row) if row is not None else None

    def _updated_claim(self, conn: sqlite3.Connection, cursor: sqlite3.Cursor) -> AudioAdmissionClaim:
        row = cursor.fetchone()
        if row is not None:
            return self._from_row(row)
        current = self._current(conn)
        if current is not None:
            raise AudioAdmissionConflict(current)
        raise AudioAdmissionStoreError("Native audio lease no longer exists.")

    def acquire(
        self,
        *,
        owner_kind: str,
        owner_id: str,
        controller_id: str,
        ttl_seconds: float = 600.0,
    ) -> AudioAdmissionClaim:
        owner_kind = _safe(owner_kind, field="owner_kind")
        owner_id = _safe(owner_id, field="owner_id")
        controller_id = _safe(controller_id, field="controller_id")
        now = self._now().astimezone(UTC)
        expires = _lease_expiry(now, ttl_seconds)
        with self._write() as conn:
            current = self._current(conn)
            if (
                current is not None
                and not current.expired(now)
                and (current.owner_kind, current.owner_id, current.controller_id)
                != (owner_kind, owner_id, controller_id)
            ):
                raise AudioAdmissionConflict(current)
            version = self._next_generation(conn, floor=current.state_version if current else 0)
            cursor = conn.execute(
                """
                INSERT INTO audio_admission_claims
                    (resource,owner_kind,owner_id,controller_id,state_version,
                     lease_expires_at,updated_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(resource) DO UPDATE SET
                    owner_kind=excluded.owner_kind,
                    owner_id=excluded.owner_id,
                    controller_id=excluded.controller_id,
                    state_version=excluded.state_version,
                    lease_expires_at=excluded.lease_expires_at,
                    updated_at=excluded.updated_at
                RETURNING *
                """,
                (_RESOURCE, owner_kind, owner_id, controller_id, version, expires, _iso(now)),
            )
            return self._updated_claim(conn, cursor)

    def renew(
        self,
        claim: AudioAdmissionClaim,
        *,
        ttl_seconds: float = 600.0,
    ) -> AudioAdmissionClaim:
        now = self._now().astimezone(UTC)
        expires = _lease_expiry(now, ttl_seconds)
        with self._write() as conn:
            cursor = conn.execute(
                f"UPDATE audio_admission_claims SET lease_expires_at=?,updated_at=? WHERE {_CLAIM_MATCH} RETURNING *",
                (expires, _iso(now), *claim.identity()),
            )
            return self._updated_claim(conn, cursor)

    def transfer(
        self,
        claim: AudioAdmissionClaim,
        *,
        owner_id: str,
    ) -> AudioAdmissionClaim:
        owner_id = _safe(owner_id, field="owner_id")
        now = self._now().astimezone(UTC)
        with self._write() as conn:
            version = self._next_generation(conn, floor=claim.state_version)
            cursor = conn.execute(
                f"""UPDATE audio_admission_claims SET owner_id=?,state_version=?,updated_at=?
                    WHERE {_CLAIM_MATCH} RETURNING *""",
                (owner_id, version, _iso(now), *claim.identity()),
            )
            return self._updated_claim(conn, cursor)

    def release(self, claim: AudioAdmissionClaim) -> bool:
        with contextlib.closing(self), self._connect() as conn:
            cursor = conn.execute(f"DELETE FROM audio_admission_claims WHERE {_CLAIM_MATCH}", claim.identity())
            return cursor.rowcount == 1

    def idle_generation(self) -> int | None:
        """Check ownership and detect a complete capture between two reads, without changing a lease."""
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT last_generation, lease_expires_at FROM {_GENERATION_TABLE}
                    LEFT JOIN audio_admission_claims USING (resource) WHERE resource=?""",
                (_RESOURCE,),
            ).fetchone()
        if row is None:
            raise AudioAdmissionStoreError("Native audio admission store is not initialized.")
        if row["lease_expires_at"] is not None:
            expiry = _parse_iso(row["lease_expires_at"])
            if expiry is None or expiry > self._now():
                return None
        return int(row["last_generation"])

    def active(self) -> AudioAdmissionClaim | None:
        now = self._now().astimezone(UTC)
        with self._connect() as conn:
            current = self._current(conn)
        if current is None or not current.expired(now):
            return current
        # A heartbeat or takeover can win the race before we acquire the lock.
        with self._write() as conn:
            current = self._current(conn)
            if current is not None and current.expired(now):
                conn.execute(f"DELETE FROM audio_admission_claims WHERE {_CLAIM_MATCH}", current.identity())
                return None
            return current
