from __future__ import annotations

import json
import math
import os
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, TypeGuard

from src.core.logging_setup import diagnostic_logging_enabled
from src.core.rest_contracts import REST_API_VERSION
from src.runtime.log_clear_state import clear_offset_for_path, load_clear_offsets, record_clear_state
from src.runtime.log_io import open_log_reader
from src.runtime.paths import data_dir, logs_dir, repo_root
from src.runtime.support_bundle import is_sensitive_key, redact_text

_LOG_PATTERNS = ("*.log", "*.jsonl", "*crash*.json", "*crash*.jsonl")
_MAX_BYTES_PER_FILE = 512_000
_MAX_FILES = 24
_MAX_LIMIT = 2_000
_DEFAULT_LIMIT = 500
_LEVEL_RE = re.compile(r"\b(CRITICAL|FATAL|ERROR|ERR|WARNING|WARN|SUCCESS|INFO|DEBUG|TRACE)\b", re.IGNORECASE)
_PRETTY_LOG_RE = re.compile(r"^\.\.\.\s+(?P<time>\d{2}:\d{2}:\d{2}\.\d{3})\s+(?P<level>[A-Z]+)\s+(?P<message>.*)$")
_TIME_ONLY_RE = re.compile(r"^(?P<hour>\d{1,2}):(?P<minute>\d{2})(?::(?P<second>\d{2})(?:\.(?P<fraction>\d+))?)?")
_SHELL_LOG_RE = re.compile(r"^(?P<timestamp_ms>\d{12,})\s+(?P<message>.*)$")
_PUBLIC_META_KEYS = {
    "active",
    "attached",
    "attempt",
    "configured",
    "category",
    "captureRouteSource",
    "channels",
    "chars",
    "count",
    "dropped_records",
    "dropped_writes",
    "enabled",
    "engine",
    "error_type",
    "errorType",
    "error_stack",
    "explicit_retry",
    "fallback_reason",
    "fallbackReason",
    "firstLiveFrameWaitMs",
    "framePipeFramesRead",
    "framePipePrebufferFramesRead",
    "framePipeLiveFramesRead",
    "from_status",
    "hasStream",
    "http_status",
    "language",
    "lastHealthCheckActive",
    "lastStartSuccess",
    "liveCaptureReady",
    "mode",
    "method",
    "model",
    "os_error",
    "post_processed",
    "prewarmRequested",
    "prewarmAdopted",
    "provider",
    "provider_error_code",
    "provider_operation",
    "upstream_error_code",
    "reason",
    "region",
    "route",
    "restore_mode",
    "resume",
    "consumer_confirmed",
    "retryable",
    "sample_rate_hz",
    "sampleRateHz",
    "sidecarStopConfirmed",
    "status",
    "source_reused",
    "download_only",
    "to_status",
    "total",
    "write_failures",
}
_PUBLIC_NUMERIC_META_KEY_RE = re.compile(r"(?:_ms|Ms|_count|Count|_chars|Chars|_bytes|Bytes|_hz|Hz)$")
_CORRELATION_ID_RE = re.compile(r"(?:tr_)?([0-9a-f]{32})")
_WORKFLOW_ID_RE = re.compile(r"[0-9a-f]{32}")
_PUBLIC_LINK_ID_KEYS = ("episode_id", "subscription_id", "job_id", "transcript_id")
_PUBLIC_META_GROUPS = {"audio_start", "error_causes", "nested"}
_MAX_PUBLIC_META_DEPTH = 4
# Keep the interactive console light even when it opens an older structured log
# whose ``meta`` still contains an O(n²) timing matrix. The complete record stays
# in the local JSONL file and dedicated metrics store; the UI only needs a small,
# diagnostic subset.
_MAX_PUBLIC_META_ITEMS = 128
_MAX_PUBLIC_META_STRING_CHARS = 640

# Retain only the bounded, redacted projection. File identity, nanosecond write
# times, size, clear boundary and requested limit all participate in freshness.
# No raw log content or unbounded per-request cache keys survive a collection.
_CACHE_LOCK = threading.Lock()
_FILE_CACHE: OrderedDict[Path, tuple[tuple[int, ...], tuple[DebugLogEntry, ...], tuple[float, ...], bool]] = (
    OrderedDict()
)


def _clone_public_value(value: Any) -> Any:
    if type(value) is dict:
        return {k: (v if type(v) not in (dict, list) else _clone_public_value(v)) for k, v in value.items()}
    if type(value) is list:
        return [item if type(item) not in (dict, list) else _clone_public_value(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class DebugLogEntry:
    source: str
    line: int
    level: str
    message: str
    timestamp: str | None = None
    timestamp_ms: int | None = None
    component: str | None = None
    context: dict[str, Any] | None = None

    def to_public(self) -> dict[str, Any]:
        payload = {
            "source": self.source,
            "line": self.line,
            "level": self.level,
            "message": self.message,
            "timestamp": self.timestamp,
            "timestampMs": self.timestamp_ms,
            "component": self.component,
        }
        if self.context:
            payload["context"] = _clone_public_value(self.context)
        return payload


def collect_debug_logs(*, limit: int = _DEFAULT_LIMIT) -> dict[str, Any]:
    limit = _clamp_limit(limit)
    ranked_entries: list[tuple[float, int, int, DebugLogEntry]] = []
    sources: list[str] = []
    truncated = False
    clear_offsets = load_clear_offsets()

    for source_index, path in enumerate(_candidate_log_files()):
        source = path.name
        sources.append(source)
        try:
            stat = path.stat()
            entries, sort_values, file_truncated = _read_entries_with_sort_values(
                path, stat=stat, start_offset=clear_offset_for_path(path, clear_offsets), limit=limit
            )
        except OSError:
            continue
        truncated = truncated or file_truncated
        for entry, sort_value in zip(entries, sort_values, strict=True):
            ranked_entries.append((sort_value, source_index, entry.line, entry))

    if len(ranked_entries) > limit:
        truncated = True
        ranked_entries.sort(key=lambda item: (item[0], item[1], item[2]))
        ranked_entries = ranked_entries[-limit:]
    else:
        ranked_entries.sort(key=lambda item: (item[0], item[1], item[2]))
    final_entries = [entry for _, _, _, entry in ranked_entries]

    return {
        "apiVersion": REST_API_VERSION,
        "items": [entry.to_public() for entry in final_entries],
        "sources": sorted(set(sources)),
        "limit": limit,
        "truncated": truncated,
        "loggingEnabled": diagnostic_logging_enabled(),
    }


def _read_entries(path: Path, *, stat: Any, start_offset: int, limit: int) -> tuple[tuple[DebugLogEntry, ...], bool]:
    entries, _, truncated = _read_entries_with_sort_values(path, stat=stat, start_offset=start_offset, limit=limit)
    return entries, truncated


def _read_entries_with_sort_values(
    path: Path, *, stat: Any, start_offset: int, limit: int
) -> tuple[tuple[DebugLogEntry, ...], tuple[float, ...], bool]:
    key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, start_offset, limit)
    with _CACHE_LOCK:
        cached = _FILE_CACHE.get(path)
        if cached is not None and cached[0] == key:
            _FILE_CACHE.move_to_end(path)
            return cached[1], cached[2], cached[3]

    text, truncated = _read_tail(path, start_offset=start_offset)
    # JSON strings can contain literal Unicode line separators. Only LF
    # delimits JSONL records, including on Windows (strip removes the CR).
    lines = text.removesuffix("\n").split("\n") if path.suffix.lower() == ".jsonl" else text.splitlines()
    recent: list[DebugLogEntry] = []
    for index in range(len(lines) - 1, -1, -1):
        entry = _parse_log_line(lines[index], source=path.name, line_number=index + 1)
        if entry is None:
            continue
        recent.append(entry)
        if len(recent) == limit:
            truncated = truncated or index > 0
            break
    fallback_timestamp_ms = stat.st_mtime * 1000.0
    entries = _resolve_time_only_timestamps(
        tuple(reversed(recent)),
        fallback_timestamp_ms=fallback_timestamp_ms,
    )
    sort_values = tuple(_entry_sort_value(entry, fallback_timestamp_ms) for entry in entries)
    # If a writer changed the file while it was read, return this bounded view
    # but do not label it a reusable snapshot of either generation.
    after = path.stat()
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) == key[:5]:
        with _CACHE_LOCK:
            _FILE_CACHE[path] = (key, entries, sort_values, truncated)
            _FILE_CACHE.move_to_end(path)
            while len(_FILE_CACHE) > _MAX_FILES:
                _FILE_CACHE.popitem(last=False)
    return entries, sort_values, truncated


def clear_debug_logs() -> dict[str, Any]:
    # Clear every generation, including files outside the bounded console view.
    cleared, failed = record_clear_state(_candidate_log_files(limit=None))
    with _CACHE_LOCK:
        _FILE_CACHE.clear()

    return {
        "apiVersion": REST_API_VERSION,
        "ok": not failed,
        "cleared": len(cleared),
        "failed": len(failed),
        "clearedSources": sorted(cleared),
        "failures": failed,
    }


def _clamp_limit(limit: int) -> int:
    if limit <= 0:
        return _DEFAULT_LIMIT
    return min(limit, _MAX_LIMIT)


def _matches_log_filename(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith((".log", ".jsonl")):
        return True
    if "crash" in lowered and lowered.endswith(".json"):
        return True
    return any(fnmatchcase(lowered, pattern) for pattern in _LOG_PATTERNS)


def _candidate_log_files(*, limit: int | None = _MAX_FILES) -> list[Path]:
    seen_dirs: set[Path] = set()
    by_path: dict[Path, int] = {}
    for directory in (logs_dir(), data_dir() / "logs", repo_root()):
        if not directory.exists():
            continue
        try:
            directory_root = directory.resolve()
        except OSError:
            continue
        if directory_root in seen_dirs:
            continue
        seen_dirs.add(directory_root)
        try:
            with os.scandir(directory_root) as it:
                for entry in it:
                    if not _matches_log_filename(entry.name):
                        continue
                    try:
                        if not entry.is_file():
                            continue
                        candidate_path = Path(entry.path).resolve()
                        if not candidate_path.is_relative_to(directory_root):
                            continue
                        if candidate_path in by_path:
                            continue
                        by_path[candidate_path] = entry.stat().st_mtime_ns
                    except OSError:
                        continue
        except OSError:
            continue

    ordered = sorted(
        by_path.items(),
        key=lambda item: (-item[1], str(item[0])),
    )
    if limit is not None and len(ordered) > limit:
        ordered = ordered[:limit]
    return [path for path, _ in ordered]


def _read_tail(path: Path, *, start_offset: int = 0) -> tuple[str, bool]:
    with open_log_reader(path) as handle:
        size = os.fstat(handle.fileno()).st_size
        start_offset = max(0, min(start_offset, size))
        readable_size = size - start_offset
        truncated = readable_size > _MAX_BYTES_PER_FILE
        if truncated:
            handle.seek(size - _MAX_BYTES_PER_FILE - 1)
            starts_on_line = handle.read(1) == b"\n"
        elif start_offset:
            handle.seek(start_offset)
        raw = handle.read(_MAX_BYTES_PER_FILE if truncated else readable_size)
    if truncated and not starts_on_line:
        raw = raw.partition(b"\n")[2]
    return raw.decode("utf-8", errors="replace"), truncated


def _parse_log_line(line: str, *, source: str, line_number: int) -> DebugLogEntry | None:
    raw_line = line.replace("\x00", "").strip()
    if not raw_line:
        return None

    is_jsonl = source.lower().endswith(".jsonl")
    if is_jsonl or raw_line.startswith("{"):
        # Decode before projecting/redacting: redacting serialized text can
        # miss escaped credentials or invalidate JSON containing quoted paths.
        payload = _decode_log_object(raw_line)
        if payload is not None:
            return _project_log_object(payload, source=source, line_number=line_number)
        if is_jsonl:
            # A partial write/tail or corrupt structured record is not a safe
            # plain-text event: its extras may contain private transcript data.
            return None

    message = redact_text(raw_line)
    pretty = _PRETTY_LOG_RE.match(message)
    if pretty:
        level = _normalize_level(pretty.group("level"))
        return DebugLogEntry(
            source=source,
            line=line_number,
            level=level,
            timestamp=pretty.group("time"),
            message=pretty.group("message").strip(),
        )

    shell = _SHELL_LOG_RE.match(message)
    if shell:
        text = shell.group("message").strip()
        return DebugLogEntry(
            source=source,
            line=line_number,
            level=_infer_level(text),
            timestamp_ms=_timestamp_ms(shell.group("timestamp_ms")),
            message=text,
        )

    return DebugLogEntry(
        source=source,
        line=line_number,
        level=_infer_level(message),
        message=message,
    )


def _decode_log_object(message: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(message)
    except ValueError, RecursionError:
        # Includes invalid JSON, oversized integers and excessive nesting.
        return None
    return payload if isinstance(payload, dict) else None


def _log_text(value: Any) -> str:
    # Never stringify a container: its children have not been allowlisted.
    return redact_text(value).strip() if isinstance(value, str) else ""


def _project_log_object(payload: dict[str, Any], *, source: str, line_number: int) -> DebugLogEntry:
    record = payload.get("record")
    if isinstance(record, dict):
        text = _log_text(record.get("message"))
        level_data = record.get("level")
        level = level_data.get("name") if isinstance(level_data, dict) else None
        time_data = record.get("time")
        timestamp = None
        if isinstance(time_data, dict):
            timestamp = _log_text(time_data.get("repr")) or _timestamp_text(time_data.get("timestamp"))
        timestamp_ms = None
        extra = record.get("extra")
    else:
        text = _log_text(payload.get("message")) or _log_text(payload.get("event"))
        level = payload.get("level")
        timestamp = _timestamp_text(payload.get("timestamp"))
        timestamp_ms = _timestamp_ms(payload.get("timestampMs"))
        extra = payload

    component = _log_text(extra.get("component")) if isinstance(extra, dict) else ""
    return DebugLogEntry(
        source=source,
        line=line_number,
        level=_normalize_level(level) if isinstance(level, str) and level else _infer_level(text),
        timestamp=timestamp,
        timestamp_ms=timestamp_ms,
        component=component or None,
        context=_public_log_context(extra),
        message=text or "Structured diagnostic event",
    )


def _public_log_context(extra: Any) -> dict[str, Any] | None:
    """Return a bounded, redacted subset of structured diagnostics for the UI.

    Runtime log files remain the full machine-readable source. The Debug Console
    receives only explicitly useful workflow fields and safe primitive metadata;
    credentials, transcript text, and arbitrary record extras never cross this
    boundary. Correlation and workflow links require validated opaque UUIDs.
    """

    if not isinstance(extra, dict):
        return None

    context: dict[str, Any] = {}
    trace_id = extra.get("trace_id")
    if isinstance(trace_id, str) and (match := _CORRELATION_ID_RE.fullmatch(trace_id)):
        context["correlationId"] = match.group(1)
    public_fields = (
        ("event", "event"),
        ("workflow", "workflow"),
        ("stage", "stage"),
        ("provider", "provider"),
        ("outcome", "outcome"),
        ("error_category", "errorCategory"),
    )
    for source_key, public_key in public_fields:
        value = extra.get(source_key)
        if isinstance(value, str) and value.strip():
            context[public_key] = redact_text(value.strip())[:_MAX_PUBLIC_META_STRING_CHARS]

    duration_ms = extra.get("duration_ms")
    if _is_finite_number(duration_ms):
        context["durationMs"] = float(duration_ms)

    milestone = extra.get("milestone")
    if isinstance(milestone, bool):
        context["milestone"] = milestone

    link_ids = {key: value for key in _PUBLIC_LINK_ID_KEYS if _is_workflow_id(value := extra.get(key))}
    budget = [_MAX_PUBLIC_META_ITEMS - len(link_ids)]
    meta = _public_meta_value(extra.get("meta"), depth=0, budget=budget)
    public_meta = meta if isinstance(meta, dict) else {}
    public_meta.update(link_ids)
    if public_meta:
        context["meta"] = public_meta

    return context or None


def _public_meta_value(
    value: Any,
    *,
    depth: int,
    budget: list[int],
    key: str | None = None,
) -> Any:
    if depth > _MAX_PUBLIC_META_DEPTH or budget[0] <= 0:
        return None

    if key in _PUBLIC_LINK_ID_KEYS:
        # Reject non-string containers too, so a diagnostic-looking child key
        # cannot turn an invalid identifier into public metadata.
        return value if _is_workflow_id(value) else None

    if isinstance(value, dict):
        # A safe leaf name does not authorize its parent or its siblings.
        if key is not None and key not in _PUBLIC_META_GROUPS:
            return None
        public: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            if budget[0] <= 0:
                break
            budget[0] -= 1
            key_text = str(raw_key)
            if is_sensitive_key(key_text):
                continue
            child = _public_meta_value(
                raw_value,
                depth=depth + 1,
                budget=budget,
                key=key_text,
            )
            if child is not None:
                public[key_text[:96]] = child
        return public or None

    if isinstance(value, (list, tuple)):
        if key not in {"error_causes", "error_stack"}:
            return None
        public_items: list[Any] = []
        for item in value[:64]:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            child = _public_meta_value(item, depth=depth + 1, budget=budget, key=key)
            if child is not None:
                public_items.append(child)
        return public_items or None

    if key is None or not _is_public_meta_key(key, value):
        return None

    if isinstance(value, bool):
        return value
    if _is_finite_number(value):
        return float(value)
    if isinstance(value, str):
        return redact_text(value)[:_MAX_PUBLIC_META_STRING_CHARS]
    if value is None and key in _PUBLIC_META_KEYS:
        return None
    return None


def _is_workflow_id(value: Any) -> bool:
    return isinstance(value, str) and _WORKFLOW_ID_RE.fullmatch(value) is not None


def _is_public_meta_key(key: str, value: Any) -> bool:
    if key in _PUBLIC_META_KEYS:
        return True
    return bool(_PUBLIC_NUMERIC_META_KEY_RE.search(key)) and _is_finite_number(value)


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _infer_level(message: str) -> str:
    match = _LEVEL_RE.search(message)
    if not match:
        lowered = message.lower()
        if "failed" in lowered or "exception" in lowered:
            return "ERROR"
        if "skipped" in lowered or "timeout" in lowered:
            return "WARNING"
        return "INFO"
    return _normalize_level(match.group(1))


def _normalize_level(level: str) -> str:
    normalized = (level or "").strip().upper()
    if normalized == "WARN":
        return "WARNING"
    if normalized == "ERR":
        return "ERROR"
    if normalized == "FATAL":
        return "CRITICAL"
    if normalized in {"TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"}:
        return normalized
    return "INFO"


def _timestamp_text(value: Any) -> str | None:
    return str(value) if _is_finite_number(value) else _log_text(value) or None


def _timestamp_ms(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        milliseconds = int(value)
    except TypeError, ValueError, OverflowError:
        return None
    # Restrict to the range representable by the console's JavaScript Date.
    return milliseconds if abs(milliseconds) <= 8_640_000_000_000_000 else None


def _resolve_time_only_timestamps(
    entries: tuple[DebugLogEntry, ...],
    *,
    fallback_timestamp_ms: float,
) -> tuple[DebugLogEntry, ...]:
    """Resolve HH:MM:SS.mmm log timestamps backwards across midnight rollovers.

    Pretty text logs (`latest.log`, `tauri-backend.log`) rotate by size and can
    span multiple days while omitting the calendar date. Naively applying the
    file's mtime date puts yesterday's afternoon lines in the future relative
    to this morning's entries, evicting recent events from the bounded window.
    """
    if not entries:
        return entries
    try:
        anchor = datetime.fromtimestamp(fallback_timestamp_ms / 1000.0)
    except ValueError, OSError, OverflowError:
        return entries

    resolved = list(entries)
    slack = timedelta(seconds=60)
    for index in range(len(resolved) - 1, -1, -1):
        entry = resolved[index]
        if entry.timestamp_ms is not None:
            try:
                entry_dt = datetime.fromtimestamp(entry.timestamp_ms / 1000.0)
                if entry_dt < anchor:
                    anchor = entry_dt
            except ValueError, OSError, OverflowError:
                pass
            continue

        timestamp = str(entry.timestamp or "").strip()
        if not timestamp:
            continue

        normalized = timestamp.replace("Z", "+00:00")
        try:
            iso_dt = datetime.fromisoformat(normalized)
            entry_dt = datetime.fromtimestamp(iso_dt.timestamp())
            if entry_dt < anchor:
                anchor = entry_dt
            continue
        except ValueError, OSError, OverflowError:
            pass

        time_match = _TIME_ONLY_RE.match(timestamp)
        if not time_match:
            continue
        fraction = (time_match.group("fraction") or "")[:6].ljust(6, "0")
        try:
            candidate = anchor.replace(
                hour=int(time_match.group("hour")),
                minute=int(time_match.group("minute")),
                second=int(time_match.group("second") or 0),
                microsecond=int(fraction or 0),
            )
            if candidate > anchor + slack:
                candidate -= timedelta(days=1)
            anchor = candidate
            resolved[index] = replace(entry, timestamp_ms=round(candidate.timestamp() * 1000.0))
        except ValueError, OSError, OverflowError:
            continue

    return tuple(resolved)


def _entry_sort_value(entry: DebugLogEntry, fallback_timestamp_ms: float) -> float:
    """Return a comparable timestamp without trusting source filename order."""
    if entry.timestamp_ms is not None:
        return float(entry.timestamp_ms)

    timestamp = str(entry.timestamp or "").strip()
    if timestamp:
        normalized = timestamp.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(normalized).timestamp() * 1000.0
        except ValueError, OSError, OverflowError:
            pass

        time_match = _TIME_ONLY_RE.match(timestamp)
        if time_match:
            fallback = datetime.fromtimestamp(fallback_timestamp_ms / 1000.0)
            fraction = (time_match.group("fraction") or "")[:6].ljust(6, "0")
            try:
                parsed = fallback.replace(
                    hour=int(time_match.group("hour")),
                    minute=int(time_match.group("minute")),
                    second=int(time_match.group("second") or 0),
                    microsecond=int(fraction or 0),
                )
                if parsed > fallback + timedelta(seconds=60):
                    parsed -= timedelta(days=1)
                return parsed.timestamp() * 1000.0
            except ValueError, OSError, OverflowError:
                pass

    # Preserve file-local order for unstructured lines while using mtime as the
    # best available cross-file approximation.
    return fallback_timestamp_ms + (entry.line / 1_000_000.0)
