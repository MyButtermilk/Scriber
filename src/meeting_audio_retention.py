"""Keep a verified, complete Opus mix after a Meeting transcript is durable."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import stat
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from loguru import logger

from src.data.meeting_store import AUDIO_ASSET_TRACK_MANIFEST_VERSION, MeetingNotFound, MeetingStore, valid_mix_inputs

_LEGACY_FILES = {
    "multitrack_flac": "meeting-tracks.mka",
    "playback_microphone": "microphone.opus",
    "playback_system": "system.opus",
}
_TRACKS = ("microphone", "mic_clean", "system", "mixed")
_FINAL_FILES = {*_LEGACY_FILES.values(), *(s + ext for s in _TRACKS for ext in (".wav", ".work.flac"))}
_CHUNK = re.compile(r"((?:microphone|mic_clean|system)-\d{6,})(?:\.partial)?(?:-[0-9a-f]{8}(?:-\d+)?)?\.wav")
_PARTIAL = re.compile(r"\.(.+)\.[0-9a-f]{32}\.partial(\.(?:flac|mka|opus|wav))")
_TRACK_SCRATCH = re.compile(
    r"\.(?:microphone|mic_clean|system|mixed)(?:\.wav\.[0-9a-f]{32}\.part|\.[0-9a-f]{32}\.provider\.(?:webm|mp3))"
)


def full_reprocess_metadata(meeting: Mapping[str, Any]) -> dict[str, Any]:
    """Only explicit full reprocessing may override the original transcription route."""
    metadata = meeting.get("captureMetadata")
    return metadata if isinstance(metadata, dict) and metadata.get("reprocessKind") == "full_transcript" else {}


def frozen_meeting_model(meeting: Mapping[str, Any], *, provider: str | None = None) -> str | None:
    """Resolve the model for this attempt, including a proposed provider on retry."""
    current = str(meeting.get("finalProvider") or "").strip().lower()
    selected = provider or current
    reprocess = full_reprocess_metadata(meeting)
    if reprocess:
        # A new full transcription owns its own choice, even for an originally local recording.
        return str(reprocess.get("reprocessFinalModel") or "").strip() if selected == current else None
    metadata = meeting.get("captureMetadata")
    if selected == "onnx_local" and isinstance(metadata, dict):
        model = metadata.get("initialOnnxModel")
        if isinstance(model, str) and model.strip():
            return model.strip()
    # Older recordings and all initial cloud jobs keep their existing resolution.
    return None


def retained_mix_source(asset: Mapping[str, Any]) -> str | None:
    """Return the input represented by the one timeline-aligned mono stream."""
    manifest = asset.get("trackManifest")
    if not isinstance(manifest, list) or len(manifest) != 1 or not isinstance(track := manifest[0], dict):
        return None
    source = track.get("source")
    duration = asset.get("durationMs")
    samples = track.get("sampleCount")
    if (
        source not in _TRACKS
        or ("inputSources" in track and not valid_mix_inputs(str(source), track["inputSources"]))
        or asset.get("kind") != "playback_mix"
        or asset.get("codec") != "opus"
        or asset.get("channels") != 1
        or asset.get("trackManifestVersion") != AUDIO_ASSET_TRACK_MANIFEST_VERSION
        or track.get("streamIndex") != 0
        or track.get("timelineOriginMs") != 0
        or track.get("codec") != "opus"
        or track.get("channels") != 1
        or track.get("sampleRate") not in (16_000, 48_000)
        or asset.get("sampleRate") != track.get("sampleRate")
        or type(duration) is not int
        or duration <= 0
        or track.get("durationMs") != duration
        or type(samples) is not int
        or samples <= 0
        # The manifest fingerprints decoded mono s16le at 16 kHz. Ogg
        # duration includes the encoder's small lead-in/end padding.
        or abs(samples - 16 * duration) > 16 * 40
        or not re.fullmatch(r"[a-f0-9]{64}", str(track.get("pcmSha256") or ""))
    ):
        return None
    return "microphone" if source == "mic_clean" else str(source)


def _plain_path(path: Path) -> bool:
    return not path.is_symlink() and not path.is_junction() and path.resolve() == path


def mix_covers_sources(
    mix: Mapping[str, Any],
    assets: Iterable[Mapping[str, Any]],
    source_ends: Mapping[str, int] | None = None,
    *,
    required_microphone_sources: frozenset[str] = frozenset(),
) -> bool:
    """Compare input provenance and the end on the Meeting clock, including leading silence."""
    source = retained_mix_source(mix)
    if source is None:
        return False
    track = mix["trackManifest"][0]
    inputs = track.get("inputSources")
    if inputs is None:
        # Before explicit input provenance, a mixed stream always preferred
        # the clean microphone whenever raw and clean tracks both existed.
        inputs = ("mic_clean", "system") if source == "mixed" else (track["source"],)
    if not required_microphone_sources.issubset(inputs):
        return False
    ends = source_ends or {}
    expected = set(ends)
    longest = max(ends.values(), default=0)
    for asset in assets:
        kind = asset.get("kind")
        if kind not in _LEGACY_FILES:
            continue
        duration = asset.get("durationMs")
        if type(duration) is not int or duration < 1:
            return False
        longest = max(longest, duration)
        if kind == "multitrack_flac":
            for track in asset.get("trackManifest") or []:
                if not isinstance(track, Mapping):
                    return False
                origin, length = track.get("timelineOriginMs"), track.get("durationMs")
                if type(origin) is not int or type(length) is not int or origin < 0 or length <= 0:
                    return False
                expected.add(str(track.get("source")))
                longest = max(longest, origin + length)
        else:
            expected.add("microphone" if kind == "playback_microphone" else "system")
    return (
        mix["durationMs"] + 40 >= longest
        and all(s in _TRACKS for s in expected)
        and (source == "mixed" or all(("microphone" if s == "mic_clean" else s) == source for s in expected))
    )


def retained_mix_path(audio_root: Path, meeting_id: str, asset: Mapping[str, Any], *, verify_hash: bool = True) -> Path:
    """Resolve the owned playback path and check its durable verification record."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", meeting_id) or retained_mix_source(asset) is None:
        raise ValueError("Invalid Meeting mix manifest.")
    relative = f"{meeting_id}/final/playback.opus"
    expected_size = asset.get("byteSize")
    expected_hash = str(asset.get("sha256") or "")
    if (
        asset.get("relativePath") != relative
        or type(expected_size) is not int
        or expected_size <= 0
        or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
    ):
        raise ValueError("Invalid Meeting mix integrity metadata.")
    path = audio_root.resolve() / relative
    if not _plain_path(path):
        raise ValueError("Meeting mix path is redirected.")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
        raise ValueError("Meeting mix size does not match.")
    if verify_hash:
        with path.open("rb") as fp:
            header = fp.read(64)
            if not header.startswith(b"OggS") or b"OpusHead" not in header:
                raise ValueError("Meeting playback is not an Ogg Opus file.")
            fp.seek(0)
            if hashlib.file_digest(fp, "sha256").hexdigest() != expected_hash:
                raise ValueError("Meeting mix failed its integrity check.")
    return path


def _retirement_candidates(folder: Path) -> dict[Path, str | None]:
    result: dict[Path, str | None] = {}
    for subdir in ("audio", "audio/quarantine", "final"):
        directory = folder / subdir
        if not _plain_path(directory):
            raise ValueError("Meeting audio directory is redirected.")
        if not directory.exists():
            continue
        for path in directory.iterdir():
            captured = None
            if subdir == "final":
                partial = _PARTIAL.fullmatch(path.name)
                owned = (
                    path.name in _FINAL_FILES
                    or _TRACK_SCRATCH.fullmatch(path.name) is not None
                    or (partial is not None and partial[1] + partial[2] in _FINAL_FILES | {"playback.opus"})
                )
            else:
                chunk = _CHUNK.fullmatch(path.name)
                owned = chunk is not None
                if chunk:
                    captured = f"{folder.name}/audio/{chunk[1]}.wav"
            if owned:
                if path.is_symlink() or path.is_junction() or not path.is_file():
                    raise ValueError("Unexpected Meeting audio artifact type.")
                result[path] = captured
    return result


def _file_identity(path: Path) -> tuple[int, int, int]:
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def compact_ready_meeting_audio(store: MeetingStore, audio_root: Path, meeting_id: str) -> bool:
    """A committed ready state and mix make interrupted file removals retryable."""
    try:
        if store.get(meeting_id)["state"] != "ready":
            return False
        assets = store.audio_assets(meeting_id)
        mixes = [item for item in assets if item["kind"] == "playback_mix"]
        if len(mixes) != 1:
            return False
        mix = mixes[0]
        path = retained_mix_path(audio_root, meeting_id, mix, verify_hash=False)
        folder = path.parent.parent
        candidates = _retirement_candidates(folder)
        checksums = store.recorded_audio_checksums(meeting_id)
        obsolete_files = {}
        for candidate, captured in candidates.items():
            if captured and captured not in checksums:
                # Recovery can quarantine a valid, uncommitted tail beyond the
                # end of the final mix. Its filename alone never proves coverage.
                continue
            identity = _file_identity(candidate)
            if captured:
                with candidate.open("rb") as fp:
                    if hashlib.file_digest(fp, "sha256").hexdigest() != checksums[captured]:
                        if candidate.parent.name != "quarantine":
                            return False
                        continue
            obsolete_files[candidate] = identity
        if (
            not obsolete_files
            and not any(a["kind"] in _LEGACY_FILES for a in assets)
            and not store.has_unpurged_audio_chunks(meeting_id)
        ):
            return True
        before = _file_identity(path)
        retained_mix_path(audio_root, meeting_id, mix)

        def remove_files(current_assets: list[dict[str, Any]], source_ends: dict[str, int]) -> None:
            # Recheck after acquiring the database write lock. Finalization,
            # retranscription and retirement can otherwise race each other.
            if not _plain_path(path) or before != _file_identity(path):
                raise ValueError("Meeting mix changed during verification.")
            if current_assets != assets or checksums != store.recorded_audio_checksums(meeting_id):
                raise ValueError("Meeting audio records changed during verification.")
            for asset in current_assets:
                kind = asset["kind"]
                if kind in _LEGACY_FILES and asset["relativePath"] != f"{meeting_id}/final/{_LEGACY_FILES[kind]}":
                    raise ValueError("Unexpected legacy Meeting asset path.")
            if not mix_covers_sources(
                mix,
                current_assets,
                source_ends,
                required_microphone_sources=store.required_microphone_sources(meeting_id),
            ):
                raise ValueError("Meeting mix does not cover all recorded sources and their timeline.")
            for obsolete, identity in obsolete_files.items():
                if not _plain_path(obsolete) or _file_identity(obsolete) != identity:
                    raise ValueError("Meeting artifact changed during verification.")
                obsolete.unlink(missing_ok=True)

        return store.commit_compact_audio(meeting_id, mix, remove_files)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, MeetingNotFound) as exc:
        logger.warning("Meeting audio compaction deferred ({})", type(exc).__name__)
        return False
