"""Durable, immutable transcript-artifact persistence.

This module deliberately owns persistence only.  Provider calls, local
diarization, and REST projections stay outside this boundary.  The store keeps
enough normalized evidence to resume an attempt after ``provider_result_ready``
without repeating the cloud request.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any


class TranscriptArtifactStoreError(RuntimeError):
    pass


class ArtifactNotFound(TranscriptArtifactStoreError):
    pass


class ArtifactConflict(TranscriptArtifactStoreError):
    """A compare-and-swap or immutable-write precondition did not hold."""


class InvalidAttemptTransition(TranscriptArtifactStoreError):
    pass


class UnsafeSnapshotValue(ValueError):
    pass


# Keep the established ``str(member)`` representation; SQLite stores ``.value``.
class AttemptState(str, Enum):  # noqa: UP042
    QUEUED = "queued"
    RESOLVING_SOURCE = "resolving_source"
    SOURCE_READY = "source_ready"
    TRANSCRIBING = "transcribing"
    PROVIDER_RESULT_READY = "provider_result_ready"
    DIARIZING = "diarizing"
    CANONICALIZING = "canonicalizing"
    COMMITTING = "committing"
    COMPLETED = "completed"
    SUPERSEDED = "superseded"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_ATTEMPT_STATES = frozenset(
    {
        AttemptState.COMPLETED,
        AttemptState.SUPERSEDED,
        AttemptState.FAILED,
        AttemptState.CANCELED,
    }
)

CANONICAL_SEGMENTS_FTS_SCHEMA_VERSION = 2
CANONICAL_SEGMENTS_FTS_SCHEMA_KEY = "canonical_segments_fts_schema_version"


ALLOWED_ATTEMPT_TRANSITIONS: dict[AttemptState, frozenset[AttemptState]] = {
    AttemptState.QUEUED: frozenset({AttemptState.RESOLVING_SOURCE, AttemptState.FAILED, AttemptState.CANCELED}),
    AttemptState.RESOLVING_SOURCE: frozenset({AttemptState.SOURCE_READY, AttemptState.FAILED, AttemptState.CANCELED}),
    AttemptState.SOURCE_READY: frozenset({AttemptState.TRANSCRIBING, AttemptState.FAILED, AttemptState.CANCELED}),
    AttemptState.TRANSCRIBING: frozenset(
        {AttemptState.PROVIDER_RESULT_READY, AttemptState.FAILED, AttemptState.CANCELED}
    ),
    AttemptState.PROVIDER_RESULT_READY: frozenset(
        {
            AttemptState.DIARIZING,
            AttemptState.CANONICALIZING,
            AttemptState.FAILED,
            AttemptState.CANCELED,
        }
    ),
    AttemptState.DIARIZING: frozenset({AttemptState.CANONICALIZING, AttemptState.FAILED, AttemptState.CANCELED}),
    AttemptState.CANONICALIZING: frozenset({AttemptState.COMMITTING, AttemptState.FAILED, AttemptState.CANCELED}),
    AttemptState.COMMITTING: frozenset({AttemptState.COMPLETED, AttemptState.SUPERSEDED, AttemptState.FAILED}),
    AttemptState.COMPLETED: frozenset(),
    AttemptState.SUPERSEDED: frozenset(),
    AttemptState.FAILED: frozenset(),
    AttemptState.CANCELED: frozenset(),
}


class AlignmentQuality(str, Enum):  # noqa: UP042
    EXACT_WORD = "exact_word"
    PROVIDER_SEGMENT = "provider_segment"
    ESTIMATED = "estimated"


class SourceAssetState(str, Enum):  # noqa: UP042
    AVAILABLE = "available"
    PURGE_PENDING = "purge_pending"
    PURGED = "purged"


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DURATION_LABEL_RE = re.compile(r"^\d+(?::\d+){1,2}$")
_FTS_TOKEN_RE = re.compile(r"\w+(?:-\w+)*", re.UNICODE)
_SAFE_TOKEN_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,255}$")
_WINDOWS_ABSOLUTE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_URI_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_COMMON_SECRET_VALUE_RE = re.compile(r"(?i)(?:bearer\s+\S+|sk-[A-Za-z0-9_-]{12,}|xox[baprs]-\S+)")
_EMBEDDED_WINDOWS_PATH_RE = re.compile(r"(?:^|\s)[A-Za-z]:[\\/]")
_SENSITIVE_KEY_PARTS = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "bearer",
        "access_token",
        "refresh_token",
        "session_token",
        "secret",
        "password",
        "credential",
        "signed_url",
        "source_url",
        "custom_vocabulary",
        "vocabulary",
        "phrase_list",
        "phrases",
        "keywords",
        "keyterms",
        "terms",
        "hotwords",
        "speech_hints",
        "context_bias",
        "prompt",
        "prompt_text",
        "url",
        "uri",
        "path",
        "file_path",
        "file",
        "filename",
        "directory",
    }
)
_SAFE_SENSITIVE_SUFFIXES = (
    "_sha256",
    "_digest",
    "_present",
    "_presence",
    "_count",
    "_length",
)


def _now() -> datetime:
    return datetime.now(UTC)


def _now_iso() -> str:
    return _now().isoformat()


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("Value must be finite, JSON-serializable data.") from exc


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except TypeError, json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _json_array(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except TypeError, json.JSONDecodeError:
        return []
    return value if isinstance(value, list) else []


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _require_sha256(value: str, *, field_name: str) -> str:
    text = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(text):
        raise ValueError(f"{field_name} must be a lowercase SHA-256 digest.")
    return text


def _safe_scalar(value: Any, *, field_name: str, allow_empty: bool = False) -> str:
    text = str(value or "").strip()
    if not text and allow_empty:
        return ""
    if not text or not _SAFE_TOKEN_RE.fullmatch(text):
        raise ValueError(f"{field_name} must be a non-empty single-line value.")
    return text


def _positive_duration_label(value: Any) -> str:
    text = _safe_scalar(value, field_name="duration")
    if not _DURATION_LABEL_RE.fullmatch(text) or not any(int(part) > 0 for part in text.split(":")):
        raise ValueError("duration must be a positive minutes/seconds or hours/minutes/seconds label.")
    return text


def _snake_key(value: str) -> str:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    value = re.sub(r"[^a-zA-Z0-9]+", "_", value)
    return value.strip("_").lower()


def _key_is_sensitive(key: str) -> bool:
    normalized = _snake_key(key)
    if normalized in _SENSITIVE_KEY_PARTS:
        return True
    return any(
        normalized.startswith(f"{part}_") or normalized.endswith(f"_{part}") or f"_{part}_" in normalized
        for part in _SENSITIVE_KEY_PARTS
    )


def _validate_safe_persisted_json(value: Any, *, field_name: str) -> Any:
    """Reject secrets and machine-local locations before SQLite sees them."""

    def visit(item: Any, path: str, key_name: str = "") -> None:
        if isinstance(item, Mapping):
            for raw_key, nested in item.items():
                if not isinstance(raw_key, str) or not raw_key:
                    raise UnsafeSnapshotValue(f"{path} contains a non-string or empty key.")
                normalized = _snake_key(raw_key)
                sensitive = _key_is_sensitive(raw_key)
                safe_metadata = normalized.endswith(_SAFE_SENSITIVE_SUFFIXES)
                if sensitive and not safe_metadata:
                    raise UnsafeSnapshotValue(f"{path}.{raw_key} may contain secret or local data.")
                if sensitive and safe_metadata:
                    if normalized.endswith(("_sha256", "_digest")):
                        if not isinstance(nested, str) or not _SHA256_RE.fullmatch(nested.lower()):
                            raise UnsafeSnapshotValue(f"{path}.{raw_key} must contain only a SHA-256 digest.")
                    elif normalized.endswith(("_present", "_presence")) and not isinstance(nested, bool):
                        raise UnsafeSnapshotValue(f"{path}.{raw_key} must be boolean metadata.")
                    elif normalized.endswith(("_count", "_length")) and (
                        isinstance(nested, bool) or not isinstance(nested, int) or nested < 0
                    ):
                        raise UnsafeSnapshotValue(f"{path}.{raw_key} must be non-negative integer metadata.")
                visit(nested, f"{path}.{raw_key}", normalized)
            return
        if isinstance(item, (list, tuple)):
            for index, nested in enumerate(item):
                visit(nested, f"{path}[{index}]", key_name)
            return
        if item is None or isinstance(item, (bool, int, float)):
            return
        if not isinstance(item, str):
            raise UnsafeSnapshotValue(f"{path} contains unsupported persisted data.")
        if "\x00" in item or "\n" in item or "\r" in item:
            raise UnsafeSnapshotValue(f"{path} must not contain control characters.")
        stripped = item.strip()
        if _EMBEDDED_WINDOWS_PATH_RE.search(stripped) or stripped.startswith(("/", "\\\\")):
            raise UnsafeSnapshotValue(f"{path} must not contain an absolute local path.")
        if _URI_RE.match(stripped):
            raise UnsafeSnapshotValue(f"{path} must not contain a URL.")
        if _COMMON_SECRET_VALUE_RE.search(stripped):
            raise UnsafeSnapshotValue(f"{path} appears to contain a credential.")

    visit(value, field_name)
    # Round-trip also rejects non-finite floats and detaches mutable caller data.
    return json.loads(_canonical_json(value))


def _relative_runtime_path(value: str, *, allow_empty: bool = False) -> str:
    raw = str(value or "").strip()
    if "\x00" in raw:
        raise ValueError("Asset paths must not contain NUL bytes.")
    if PureWindowsPath(raw).drive:
        raise ValueError("Asset paths must not contain a Windows drive or UNC share.")
    if _URI_RE.match(raw):
        raise ValueError("Asset paths must be local paths relative to SCRIBER_DATA_DIR.")
    text = raw.replace("\\", "/")
    if not text and allow_empty:
        return ""
    if not text or text.startswith(("/", "//")) or _WINDOWS_ABSOLUTE_RE.match(text):
        raise ValueError("Asset paths must be relative to SCRIBER_DATA_DIR.")
    path = PurePosixPath(text)
    if any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("Asset paths must be normalized and remain under SCRIBER_DATA_DIR.")
    return path.as_posix()


def _normalize_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _preview(value: str, max_words: int = 16) -> str:
    words = value.split()
    if not words:
        return ""
    return " ".join(words[:max_words]) + ("..." if len(words) > max_words else "")


def _fts_query(value: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(str(value or "").lower())
    return " AND ".join(f'"{token}"*' if len(token) >= 2 else f'"{token}"' for token in tokens[:12])


def _speaker_key(value: str | int | None) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        raise ValueError("speaker_key must not be boolean.")
    text = str(value).strip()
    if not text or not _SAFE_TOKEN_RE.fullmatch(text):
        raise ValueError("speaker_key must be a single-line value when present.")
    return text


def _attempt_state(value: AttemptState | str) -> AttemptState:
    return value if isinstance(value, AttemptState) else AttemptState(str(value))


def _alignment_quality(value: AlignmentQuality | str) -> AlignmentQuality:
    return value if isinstance(value, AlignmentQuality) else AlignmentQuality(str(value))


@dataclass(frozen=True)
class RouteSnapshotDraft:
    workload: str
    source_track: str
    provider: str
    model: str
    transport: str
    language: str
    response_shape: str
    timestamp_mode: str
    diarization_mode: str
    parser_id: str
    parser_version: str
    request_options: Mapping[str, Any] = field(default_factory=dict)
    local_worker_manifest: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RouteSnapshot:
    id: str
    attempt_id: str
    transcript_id: str
    workload: str
    source_track: str
    provider: str
    model: str
    transport: str
    language: str
    response_shape: str
    timestamp_mode: str
    diarization_mode: str
    parser_id: str
    parser_version: str
    request_options: dict[str, Any]
    local_worker_manifest: dict[str, Any]
    snapshot_sha256: str
    created_at: str


@dataclass(frozen=True)
class AttemptRecord:
    id: str
    transcript_id: str
    attempt_number: int
    workload: str
    state: AttemptState
    state_version: int
    expected_head_generation: int
    lease_owner: str
    lease_expires_at: str
    error_code: str
    error_message: str
    canonical_artifact_id: str
    created_at: str
    updated_at: str
    finished_at: str


@dataclass(frozen=True)
class StageUnit:
    source_track: str
    start_ms: int
    end_ms: int
    text: str
    speaker_key: str | int | None = None
    speaker_label: str = ""
    timing_origin: str = "provider"
    speaker_origin: str = "none"
    alignment_quality: AlignmentQuality | str = AlignmentQuality.PROVIDER_SEGMENT
    provider_native_id: str = ""


@dataclass(frozen=True)
class NormalizedStageResult:
    id: str
    attempt_id: str
    route_snapshot_id: str
    transcript_text: str
    units: tuple[StageUnit, ...]
    evidence: dict[str, Any]
    result_sha256: str
    created_at: str


@dataclass(frozen=True)
class TrackStageResult:
    id: str
    attempt_id: str
    route_snapshot_id: str
    source_track: str
    transcript_text: str
    units: tuple[StageUnit, ...]
    evidence: dict[str, Any]
    result_sha256: str
    created_at: str


@dataclass(frozen=True)
class TrackDerivationResult:
    id: str
    attempt_id: str
    route_snapshot_id: str
    parent_stage_result_id: str
    source_track: str
    derivation_kind: str
    units: tuple[StageUnit, ...]
    evidence: dict[str, Any]
    result_sha256: str
    created_at: str


@dataclass(frozen=True)
class RecoveryBundle:
    attempt: AttemptRecord
    route_snapshot: RouteSnapshot
    stage_result: NormalizedStageResult


@dataclass(frozen=True)
class TrackRecoveryBundle:
    attempt: AttemptRecord
    route_snapshot: RouteSnapshot
    track_results: tuple[TrackStageResult, ...]
    track_derivations: tuple[TrackDerivationResult, ...] = ()


@dataclass(frozen=True)
class CanonicalSegmentDraft:
    source_track: str
    start_ms: int
    end_ms: int
    text: str
    speaker_key: str | int | None = None
    speaker_label: str = ""
    timing_origin: str = "provider"
    speaker_origin: str = "none"
    alignment_quality: AlignmentQuality | str = AlignmentQuality.PROVIDER_SEGMENT
    provider_native_id: str = ""


@dataclass(frozen=True)
class CanonicalSegment:
    artifact_id: str
    segment_id: str
    order_index: int
    source_track: str
    start_ms: int
    end_ms: int
    duration_ms: int
    text: str
    speaker_key: str
    speaker_label: str
    timing_origin: str
    speaker_origin: str
    alignment_quality: AlignmentQuality
    provider_native_id: str
    occurrence_index: int


@dataclass(frozen=True)
class ArtifactInputDraft:
    input_kind: str
    input_id: str
    input_sha256: str
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CanonicalArtifact:
    id: str
    transcript_id: str
    attempt_id: str
    generation: int
    route_snapshot_id: str
    stage_result_id: str
    schema_version: int
    artifact_sha256: str
    created_at: str
    segments: tuple[CanonicalSegment, ...] = ()


@dataclass(frozen=True)
class CanonicalHead:
    transcript_id: str
    artifact_id: str
    generation: int
    updated_at: str


@dataclass(frozen=True)
class CanonicalCommitResult:
    artifact: CanonicalArtifact | None
    head: CanonicalHead | None
    attempt: AttemptRecord
    committed: bool
    superseded: bool


@dataclass(frozen=True)
class SourceAsset:
    id: str
    transcript_id: str
    source_track: str
    asset_kind: str
    purpose: str
    state: SourceAssetState
    state_version: int
    relative_path: str
    sha256: str
    byte_count: int
    tombstone_reason: str
    created_at: str
    updated_at: str
    purged_at: str

    def to_public(self) -> dict[str, Any]:
        """Public state intentionally omits machine-local paths and digests."""
        return {
            "id": self.id,
            "transcriptId": self.transcript_id,
            "sourceTrack": self.source_track,
            "assetKind": self.asset_kind,
            "purpose": self.purpose,
            "state": self.state.value,
            "byteCount": self.byte_count,
            "tombstoneReason": self.tombstone_reason,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "purgedAt": self.purged_at,
        }
