from __future__ import annotations

import json
import math
import os
import threading
from dataclasses import dataclass
from datetime import datetime
from math import ceil
from pathlib import Path
from typing import Any

from src.runtime.paths import database_path
from src.runtime.sqlite_guard import ThreadLocalSQLiteStore

# A stored report above this size still spells out every pair of markers.
_EXPANDED_REPORT_CHARS = 8192
_OFFSETS_KEY = "offsetsMs"
_EXTRA_KEY = "extraMs"


def _now_iso() -> str:
    return datetime.now().isoformat()


def _expand_offsets(offsets: dict[str, float]) -> dict[str, float]:
    ordered = list(offsets.items())
    return {
        f"{source}_to_{target}_ms": target_ms - source_ms
        for index, (source, source_ms) in enumerate(ordered)
        for target, target_ms in ordered[index + 1 :]
    }


def _pack_segments(segments: dict[str, float]) -> dict[str, Any]:
    """Store one offset per marker instead of every pair between markers.

    A report starts with the distances from its first marker to all others, in
    time order. They imply the remaining pairs: fifty markers produce about 1,200
    pairs and 50 KB of JSON per dictation, but only fifty offsets. Anything that
    does not follow from the offsets is kept as is.
    """
    keys = list(segments)
    if len(keys) < 3:
        return segments
    parts = keys[0].split("_to_")
    for end in range(1, len(parts)):
        source = "_to_".join(parts[:end])
        prefix = f"{source}_to_"
        offsets = {source: 0.0}
        for key in keys:
            if not key.startswith(prefix) or not key.endswith("_ms"):
                break
            offsets[key[len(prefix) : -len("_ms")]] = segments[key]
        implied = _expand_offsets(offsets)
        if len(implied) < 3 or any(
            key not in segments or abs(segments[key] - value) > 1e-6 for key, value in implied.items()
        ):
            continue
        packed: dict[str, Any] = {_OFFSETS_KEY: offsets}
        extra = {key: value for key, value in segments.items() if key not in implied}
        if extra:
            packed[_EXTRA_KEY] = extra
        return packed
    return segments


def _finite_floats(raw: Any) -> dict[str, float]:
    result: dict[str, float] = {}
    for key, value in raw.items() if isinstance(raw, dict) else ():
        try:
            number = float(value)
        except TypeError, ValueError:
            continue
        if math.isfinite(number):
            result[str(key)] = number
    return result


def _unpack_segments(raw: str | None) -> dict[str, float]:
    try:
        parsed = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    if isinstance(parsed, dict) and isinstance(parsed.get(_OFFSETS_KEY), dict):
        segments = _expand_offsets(_finite_floats(parsed[_OFFSETS_KEY]))
        segments.update(_finite_floats(parsed.get(_EXTRA_KEY)))
        return segments
    return _finite_floats(parsed)


@dataclass(frozen=True)
class HotPathMetric:
    session_id: str
    total_ms: float
    segments: dict[str, float]
    created_at: str


class LatencyMetricsStore(ThreadLocalSQLiteStore):
    """Persisted hot-path latency reports for local RALPH loops."""

    def __init__(self, db_path: Path | None = None):
        super().__init__(db_path or database_path())
        self._lock = threading.Lock()
        try:
            self._retention_rows = max(
                1,
                min(
                    1_000_000,
                    int(os.getenv("SCRIBER_HOT_PATH_METRICS_RETENTION", "5000") or 5000),
                ),
            )
        except TypeError, ValueError:
            self._retention_rows = 5000
        self.init_schema()

    def init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    CREATE TABLE IF NOT EXISTS hot_path_metrics (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        session_id TEXT NOT NULL,
                        total_ms REAL NOT NULL,
                        segments_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
            )
            conn.execute(
                """
                    CREATE INDEX IF NOT EXISTS idx_hot_path_metrics_created_at
                    ON hot_path_metrics(created_at DESC)
                    """
            )
            conn.commit()

    def record(self, session_id: str, segments: dict[str, float]) -> HotPathMetric:
        payload = _finite_floats(segments)
        total_ms = payload.get("activation_received_to_final_text_observed_ms")
        if total_ms is None:
            total_ms = payload.get("activation_received_to_first_paste_ms")
        if total_ms is None:
            total_ms = payload.get("hotkey_received_to_first_paste_ms")
        if total_ms is None:
            total_ms = max(payload.values(), default=0.0)
        metric = HotPathMetric(
            session_id=session_id,
            total_ms=float(total_ms),
            segments=payload,
            created_at=_now_iso(),
        )
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                    INSERT INTO hot_path_metrics (session_id, total_ms, segments_json, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                (
                    metric.session_id,
                    metric.total_ms,
                    json.dumps(_pack_segments(metric.segments), ensure_ascii=False),
                    metric.created_at,
                ),
            )
            conn.execute(
                """
                    DELETE FROM hot_path_metrics
                    WHERE id <= COALESCE(
                        (
                            SELECT id FROM hot_path_metrics
                            ORDER BY id DESC
                            LIMIT 1 OFFSET ?
                        ),
                        -1
                    )
                    """,
                (self._retention_rows,),
            )
            conn.commit()
        return metric

    def compact_expanded_reports(self, *, batch: int = 20) -> int:
        """Pack one batch of reports written by older versions, newest first.

        Returns the number of rows changed; call again until it returns zero. The
        freed pages stay in the database file for later transcripts to reuse.
        """
        with self._lock:
            conn = self._connect()
            conn.execute(
                f"""CREATE INDEX IF NOT EXISTS idx_hot_path_metrics_expanded
                    ON hot_path_metrics(id) WHERE length(segments_json) > {_EXPANDED_REPORT_CHARS}"""
            )
            rows = conn.execute(
                f"""SELECT id, segments_json FROM hot_path_metrics
                    WHERE length(segments_json) > {_EXPANDED_REPORT_CHARS}
                    ORDER BY id DESC LIMIT ?""",
                (max(1, int(batch)),),
            ).fetchall()
            updates = []
            for row in rows:
                packed = json.dumps(_pack_segments(_unpack_segments(row["segments_json"])), ensure_ascii=False)
                if len(packed) <= _EXPANDED_REPORT_CHARS:
                    updates.append((packed, row["id"]))
            with conn:
                conn.executemany("UPDATE hot_path_metrics SET segments_json = ? WHERE id = ?", updates)
        return len(updates)

    def latest(self, *, limit: int = 50) -> list[HotPathMetric]:
        query_limit = max(1, min(1000, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT session_id, total_ms, segments_json, created_at
                FROM hot_path_metrics
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (query_limit,),
            ).fetchall()

        metrics: list[HotPathMetric] = []
        for row in rows:
            try:
                total_ms = float(row["total_ms"] or 0.0)
            except TypeError, ValueError:
                total_ms = 0.0
            if not math.isfinite(total_ms):
                total_ms = 0.0
            metrics.append(
                HotPathMetric(
                    session_id=row["session_id"],
                    total_ms=total_ms,
                    segments=_unpack_segments(row["segments_json"]),
                    created_at=row["created_at"] or "",
                )
            )
        return metrics

    def summarize(self, *, limit: int = 200) -> dict[str, float | int]:
        metrics = self.latest(limit=limit)
        return self._summarize_metrics(metrics)

    def snapshot(
        self,
        *,
        limit: int = 200,
    ) -> tuple[dict[str, float | int], list[HotPathMetric]]:
        metrics = self.latest(limit=limit)
        return self._summarize_metrics(metrics), metrics

    @staticmethod
    def _summarize_metrics(metrics: list[HotPathMetric]) -> dict[str, float | int]:
        values = sorted([m.total_ms for m in metrics if m.total_ms >= 0.0])
        if not values:
            return {
                "count": 0,
                "minMs": 0.0,
                "p50Ms": 0.0,
                "p95Ms": 0.0,
                "p99Ms": 0.0,
                "maxMs": 0.0,
            }

        def percentile(pct: float) -> float:
            if not values:
                return 0.0
            idx = max(0, min(len(values) - 1, int(ceil((pct / 100.0) * len(values)) - 1)))
            return float(values[idx])

        return {
            "count": len(values),
            "minMs": float(values[0]),
            "p50Ms": percentile(50.0),
            "p95Ms": percentile(95.0),
            "p99Ms": percentile(99.0),
            "maxMs": float(values[-1]),
        }
