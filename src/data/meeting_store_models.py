"""Persistent meeting workspace data model.

The meeting store deliberately keeps live transcription revisions separate from
the canonical post-meeting transcript. Audio capture and provider orchestration
sit above this module; all mutations here are short SQLite transactions so an
interrupted desktop process can recover the last durable state.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

OPEN_STATES = frozenset({"starting", "recording", "paused", "stopping", "finalizing", "analyzing"})
TERMINAL_STATES = frozenset(
    {"ready", "capture_failed", "finalization_failed", "analysis_failed", "interrupted", "discarded"}
)
MEETING_STATES = OPEN_STATES | TERMINAL_STATES
ALIGNMENT_QUALITIES = frozenset({"exact_word", "provider_segment", "estimated"})
AUDIO_ASSET_TRACK_MANIFEST_VERSION = 2
AUDIO_ASSET_TRACK_SOURCES = frozenset({"microphone", "mic_clean", "system", "mixed"})
TRANSCRIPT_CHECKPOINT_SCHEMA_VERSION = 3
MEETING_SEGMENTS_FTS_SCHEMA_VERSION = 2
MEETING_SEGMENTS_FTS_SCHEMA_KEY = "meeting_segments_fts_schema_version"
# Version 1 keys output FTS rows on the base-table rowid. Version 0 (legacy)
# matched the UNINDEXED output_id column, which made each repair quadratic.
MEETING_OUTPUTS_FTS_SCHEMA_VERSION = 1
MEETING_OUTPUTS_FTS_SCHEMA_KEY = "meeting_outputs_fts_schema_version"
VOICE_PROFILE_MATCH_THRESHOLD = 0.82
VOICE_PROFILE_MATCH_MARGIN = 0.08
VOICE_PROFILE_PREVIEW_MAX_BYTES = 384 * 1024
VOICE_PROFILE_PREVIEW_SOURCES = frozenset({"enrollment", "microphone", "system"})
# A compact base every 10 minutes keeps work bounded. Delta checkpoints carry
# an additional previous-base tail, so one corrupt base row cannot invalidate
# the rest of a long meeting's recovery interval.
TRANSCRIPT_CHECKPOINT_BASE_INTERVAL = 20
FINAL_PROVIDER_RETRY_STATES = frozenset({"finalization_failed", "capture_failed", "interrupted"})
MEETING_PROCESSING_PHASES = frozenset({"finalize", "analysis"})
MEETING_PROCESSING_STATE_BY_PHASE = {
    "finalize": "finalizing",
    "analysis": "analyzing",
}
MEETING_AUDIO_SPEAKER_LABEL = "Meeting audio"
MAX_MEETING_NOTE_BODY_UTF8_BYTES = 48 * 1024
MAX_MEETING_NOTE_WRITE_GENERATION = (1 << 53) - 1
_MEETING_NOTE_WRITER_ID_RE = re.compile(r"[A-Za-z0-9_-]{16,96}\Z")

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "starting": frozenset({"recording", "finalizing", "capture_failed", "interrupted", "discarded"}),
    "recording": frozenset({"paused", "stopping", "capture_failed", "interrupted", "discarded"}),
    "paused": frozenset({"recording", "stopping", "capture_failed", "interrupted", "discarded"}),
    "stopping": frozenset({"finalizing", "finalization_failed", "capture_failed", "interrupted"}),
    "finalizing": frozenset({"analyzing", "ready", "finalization_failed", "interrupted"}),
    "analyzing": frozenset({"ready", "analysis_failed", "interrupted"}),
    "finalization_failed": frozenset({"finalizing", "discarded"}),
    "analysis_failed": frozenset({"analyzing", "ready", "discarded"}),
    "capture_failed": frozenset({"finalizing", "discarded"}),
    "interrupted": frozenset({"recording", "finalizing", "discarded"}),
    "ready": frozenset({"analyzing", "discarded"}),
    "discarded": frozenset(),
}


def meeting_owns_audio(meeting: Mapping[str, Any] | None) -> bool:
    """Whether an open Meeting still uses the microphone.

    Transcription and analysis work on saved audio, so dictation may run then. A
    stopping Meeting can still hold its capture and therefore counts.
    """
    return meeting is not None and meeting.get("state") not in {"finalizing", "analyzing"}


class MeetingStoreError(RuntimeError):
    """Base class for meeting persistence errors."""


class MeetingNotFound(MeetingStoreError):
    pass


class MeetingConflict(MeetingStoreError):
    pass


class VoiceLibraryDisabled(MeetingConflict):
    pass


class InvalidMeetingTransition(MeetingStoreError):
    pass


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _touch_processing_meeting(conn: sqlite3.Connection, meeting_id: str, now: str) -> None:
    """Report a partial result with its own commit.

    An open workspace polls only the Meeting summary while saved audio is
    processed. It reads the complete detail once ``updated_at`` has changed.
    """
    conn.execute(
        "UPDATE meetings SET updated_at=? WHERE id=? AND state IN ('finalizing','analyzing')",
        (now, meeting_id),
    )


_COMPACT_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))


def _json(value: Any) -> str:
    return _COMPACT_JSON_ENCODER.encode(value)


def _loads(value: str | None, fallback: Any) -> Any:
    if not value:
        return fallback
    try:
        return json.loads(value)
    except TypeError, json.JSONDecodeError:
        return fallback


def _normalized_meeting_note_body(body: str) -> str:
    normalized = str(body).strip()
    if len(normalized.encode("utf-8")) > MAX_MEETING_NOTE_BODY_UTF8_BYTES:
        raise ValueError("Meeting note exceeds the 48 KiB UTF-8 size limit.")
    return normalized


def _generated_speaker_profile_name(profile_id: str) -> str:
    return f"Speaker {str(profile_id)[:6]}"


def _is_generated_speaker_profile_name(profile_id: str, display_name: str) -> bool:
    return " ".join(str(display_name).split()).casefold() == _generated_speaker_profile_name(profile_id).casefold()


def _stable_meeting_speaker_id(
    meeting_id: str,
    revision: str,
    source: str,
    speaker_label: str,
) -> str:
    """Return the existing content-stable, meeting-local speaker identity."""
    return hashlib.sha256(f"{meeting_id}\0{revision}\0{source}\0{speaker_label.casefold()}".encode()).hexdigest()[:32]


_STABLE_ACTION_ID_RE = re.compile(r"action-[0-9a-f]{20}\Z")


def _action_semantic_key(value: Any) -> str:
    return " ".join(re.findall(r"\w+", str(value or "").casefold()))


def _action_segment_ids(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(str(item) for item in value if str(item)))


def _action_collision_id(
    preferred_id: str,
    text: str,
    segment_ids: list[str],
    *,
    salt: int = 0,
) -> str:
    """Resolve legacy/model ID collisions without dropping a new action."""
    citation_key = "\0".join(sorted(set(segment_ids)))
    digest = hashlib.sha256(
        (f"meeting-action-collision-v1\0{preferred_id}\0{_action_semantic_key(text)}\0{citation_key}\0{salt}").encode()
    ).hexdigest()[:20]
    return f"action-{digest}"


def _action_user_match_score(incoming: dict[str, Any], existing: dict[str, Any]) -> float | None:
    """Score only strong evidence that a regenerated action is the edited row."""
    incoming_id = str(incoming["id"])
    existing_id = str(existing["id"])
    if incoming_id == existing_id and _STABLE_ACTION_ID_RE.fullmatch(incoming_id):
        # Content fields can legitimately differ because the user edited them;
        # a content-addressed ID remains the authoritative generated identity.
        return 10_000.0

    incoming_key = _action_semantic_key(incoming["text"])
    existing_key = _action_semantic_key(existing["text"])
    incoming_citations = set(incoming["segmentIds"])
    existing_citations = set(existing["segmentIds"])
    overlap = incoming_citations & existing_citations
    if incoming_key and incoming_key == existing_key:
        return 9_000.0 + len(overlap)
    if not incoming_key or not existing_key or not overlap:
        return None

    incoming_tokens = set(incoming_key.split())
    existing_tokens = set(existing_key.split())
    token_union = incoming_tokens | existing_tokens
    token_similarity = len(incoming_tokens & existing_tokens) / len(token_union) if token_union else 0.0
    citation_similarity = len(overlap) / max(1, min(len(incoming_citations), len(existing_citations)))
    if token_similarity < 0.45:
        return None
    return 1_000.0 + token_similarity * 100.0 + citation_similarity * 10.0


@dataclass(frozen=True)
class MeetingCreate:
    title: str
    language: str = "auto"
    transcription_mode: str = "live_final"
    live_provider: str = "soniox"
    final_provider: str = "soniox_async"
    analysis_model: str = ""
    aec_enabled: bool = True
    voice_library_enabled: bool = False
    consent_confirmed: bool = False
    origin: str = "captured"
    audio_retention_days: int = 0
    smart_turn_enabled: bool = True
    auto_analyze: bool = True
    capture_metadata: dict[str, Any] | None = None


def valid_mix_inputs(source: str, inputs: Any) -> bool:
    if not isinstance(inputs, list) or not inputs:
        return False
    if not all(isinstance(s, str) and s in ("microphone", "mic_clean", "system") for s in inputs):
        return False
    sources = set(inputs)
    if len(sources) != len(inputs):
        return False
    if "system" in sources and len(sources) > 1:
        return source == "mixed"
    return source in sources
