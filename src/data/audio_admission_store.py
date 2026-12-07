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
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from src import database
from src.runtime.sqlite_guard import GuardedConnection

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_.:-]{1,160}$")
_RESOURCE = "native_audio"
_GENERATION_TABLE = "audio_admission_generations"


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


class AudioAdmissionStore:
    def __init__(
        self,
        db_path: Path | None = None,
        *,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.db_path = Path(db_path or database._DB_PATH)
        self._now = now
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: list[GuardedConnection] = []
        self._dir_ensured = False

    def _connect(self) -> GuardedConnection:
        cached = getattr(self._local, "conn", None)
        cached_path = getattr(self._local, "db_path", None)
        if cached is not None and cached_path == self.db_path:
            try:
                # Verify connection is still open without roundtripping disk.
                _ = cached.in_transaction
                return cached
            except sqlite3.ProgrammingError:
                self._local.conn = None
        if not self._dir_ensured:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._dir_ensured = True
        conn = sqlite3.connect(self.db_path, timeout=10.0, factory=GuardedConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA cache_size=-512")
        self._local.conn = conn
        self._local.db_path = self.db_path
        with self._conns_lock:
            self._conns.append(conn)
        return conn

    def close(self) -> None:
        with self._conns_lock:
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            with contextlib.suppress(Exception):
                conn.close()
        self._local.conn = None

    def initialize(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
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
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self.close()

    @staticmethod
    def _next_generation(conn: sqlite3.Connection, *, floor: int = 0) -> int:
        row = conn.execute(
            f"SELECT last_generation FROM {_GENERATION_TABLE} WHERE resource=?",
            (_RESOURCE,),
        ).fetchone()
        if row is None:
            raise AudioAdmissionStoreError("Native audio admission store is not initialized.")
        generation = max(int(row["last_generation"]), int(floor)) + 1
        conn.execute(
            f"UPDATE {_GENERATION_TABLE} SET last_generation=? WHERE resource=?",
            (generation, _RESOURCE),
        )
        return generation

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
        ttl = float(ttl_seconds)
        if not 5.0 <= ttl <= 86_400.0:
            raise ValueError("ttl_seconds must be between 5 and 86400 seconds.")
        now = self._now().astimezone(UTC)
        expires = now + timedelta(seconds=ttl)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
            previous_version = 0
            if row is not None:
                current = self._from_row(row)
                previous_version = current.state_version
                current_expiry = _parse_iso(current.lease_expires_at)
                same_owner = (
                    current.owner_kind == owner_kind
                    and current.owner_id == owner_id
                    and current.controller_id == controller_id
                )
                if current_expiry is not None and current_expiry > now and not same_owner:
                    raise AudioAdmissionConflict(current)
            version = self._next_generation(conn, floor=previous_version)
            conn.execute(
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
                """,
                (
                    _RESOURCE,
                    owner_kind,
                    owner_id,
                    controller_id,
                    version,
                    _iso(expires),
                    _iso(now),
                ),
            )
            persisted = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
            conn.commit()
            return self._from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def renew(
        self,
        claim: AudioAdmissionClaim,
        *,
        ttl_seconds: float = 600.0,
    ) -> AudioAdmissionClaim:
        ttl = float(ttl_seconds)
        if not 5.0 <= ttl <= 86_400.0:
            raise ValueError("ttl_seconds must be between 5 and 86400 seconds.")
        now = self._now().astimezone(UTC)
        expires = now + timedelta(seconds=ttl)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                """
                UPDATE audio_admission_claims
                SET lease_expires_at=?,updated_at=?
                WHERE resource=? AND owner_kind=? AND owner_id=?
                  AND controller_id=? AND state_version=?
                """,
                (
                    _iso(expires),
                    _iso(now),
                    _RESOURCE,
                    claim.owner_kind,
                    claim.owner_id,
                    claim.controller_id,
                    claim.state_version,
                ),
            )
            if cursor.rowcount != 1:
                row = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
                if row is not None:
                    raise AudioAdmissionConflict(self._from_row(row))
                raise AudioAdmissionStoreError("Native audio lease no longer exists.")
            persisted = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
            conn.commit()
            return self._from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def transfer(
        self,
        claim: AudioAdmissionClaim,
        *,
        owner_id: str,
    ) -> AudioAdmissionClaim:
        owner_id = _safe(owner_id, field="owner_id")
        now = self._now().astimezone(UTC)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            version = self._next_generation(conn, floor=claim.state_version)
            cursor = conn.execute(
                """
                UPDATE audio_admission_claims
                SET owner_id=?,state_version=?,updated_at=?
                WHERE resource=? AND owner_kind=? AND owner_id=?
                  AND controller_id=? AND state_version=?
                """,
                (
                    owner_id,
                    version,
                    _iso(now),
                    _RESOURCE,
                    claim.owner_kind,
                    claim.owner_id,
                    claim.controller_id,
                    claim.state_version,
                ),
            )
            if cursor.rowcount != 1:
                row = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
                if row is not None:
                    raise AudioAdmissionConflict(self._from_row(row))
                raise AudioAdmissionStoreError("Native audio lease no longer exists.")
            persisted = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
            conn.commit()
            return self._from_row(persisted)
        except Exception:
            conn.rollback()
            raise

    def release(self, claim: AudioAdmissionClaim) -> bool:
        conn = self._connect()
        try:
            cursor = conn.execute(
                """
                DELETE FROM audio_admission_claims
                WHERE resource=? AND owner_kind=? AND owner_id=?
                  AND controller_id=? AND state_version=?
                """,
                (
                    _RESOURCE,
                    claim.owner_kind,
                    claim.owner_id,
                    claim.controller_id,
                    claim.state_version,
                ),
            )
            conn.commit()
            return cursor.rowcount == 1
        except Exception:
            conn.rollback()
            raise
        finally:
            self.close()

    def active(self) -> AudioAdmissionClaim | None:
        now = self._now().astimezone(UTC)
        conn = self._connect()
        # Fast read-only path: avoid taking a write lock when no expired claim
        # needs deletion (99.9% of Live Mic starts).
        row = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
        if row is None:
            return None
        current = self._from_row(row)
        expiry = _parse_iso(current.lease_expires_at)
        if expiry is not None and expiry > now:
            return current
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM audio_admission_claims WHERE resource=?", (_RESOURCE,)).fetchone()
            if row is None:
                conn.commit()
                return None
            current = self._from_row(row)
            expiry = _parse_iso(current.lease_expires_at)
            if expiry is None or expiry <= now:
                conn.execute(
                    "DELETE FROM audio_admission_claims WHERE resource=? AND state_version=?",
                    (_RESOURCE, current.state_version),
                )
                conn.commit()
                return None
            conn.commit()
            return current
        except Exception:
            conn.rollback()
            raise
