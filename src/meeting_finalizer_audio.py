"""Audio validation, track preparation, consolidation, and echo filtering for MeetingFinalizer."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import wave
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from loguru import logger

from src.meeting_audio_retention import (
    full_reprocess_metadata,
    mix_covers_sources,
    retained_mix_path,
)
from src.runtime.cancellation import to_thread_cancellation_barrier
from src.runtime.ffmpeg_commands import (
    lossless_flac_track_args,
    meeting_opus_playback_args,
    mp3_transcode_args,
    webm_opus_transcode_args,
)

# A full PCM copy needs 115 MB for an hour. This leaves ample room for a second one.
_PARALLEL_TRACKS_FREE_BYTES = 4 * 1024**3
_CLIPS_PER_FFMPEG = 16

if TYPE_CHECKING:
    from src.data.meeting_store import MeetingStore
    from src.data.transcript_artifact_store import StageUnit, TranscriptArtifactStore


def _mf() -> Any:
    return sys.modules["src.meeting_finalizer"]


@dataclass(frozen=True)
class PreparedMeetingTrack:
    path: Path
    duration_ms: int
    timeline_origin_ms: int
    sample_count: int
    pcm_sha256: str
    playback_mix_sha256: str | None = None
    input_sources: tuple[str, ...] = ()


class _MeetingFinalizerAudioMixin:
    """Audio track validation, FFmpeg transcoding, consolidation, and echo removal."""

    audio_root: Path
    store: MeetingStore
    artifact_store: TranscriptArtifactStore
    _provider_derivative_tasks: dict[str, asyncio.Task[Path]]
    # Set while a first finalization prepares tracks that all need an encoded upload.
    _upload_transport: str | None = None

    if TYPE_CHECKING:

        def _frozen_meeting_route(self, meeting: dict[str, Any]) -> Any: ...
        @staticmethod
        def _route_snapshot_matches(actual: Any, expected: Any) -> bool: ...
        @staticmethod
        def _attempt_belongs_to_current_reprocess(meeting: dict[str, Any], attempt: Any) -> bool: ...

    def _validated_chunks(self, meeting_id: str, source: str) -> list[dict[str, Any]]:
        valid: list[dict[str, Any]] = []
        root = self.audio_root.resolve()
        for chunk in self.store.audio_chunks(meeting_id, source):
            path = (root / str(chunk["relativePath"])).resolve()
            reason = ""
            try:
                if root not in path.parents or not path.is_file():
                    raise ValueError("unsafe-or-missing")
                if chunk.get("sha256") and self._sha256_file(path) != chunk["sha256"]:
                    raise ValueError("checksum-mismatch")
                with wave.open(str(path), "rb") as handle:
                    if (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) != (1, 2, 16_000):
                        raise ValueError("invalid-pcm-format")
                    frames = handle.getnframes()
                    if frames <= 0:
                        raise ValueError("empty-wav")
                    # A truncated PCM body can still declare a valid WAV header.
                    handle.setpos(frames - 1)
                    if len(handle.readframes(1)) != 2:
                        raise ValueError("truncated-wav")
            except (EOFError, wave.Error, ValueError) as exc:
                reason = str(exc) or type(exc).__name__
            except OSError as exc:
                # Access-denied/sharing violations can be transient on Windows
                # (scanner/indexer/AV). Preserve the complete chunk so retry can
                # validate it; only deterministic content/path failures are
                # quarantined as corrupt audio.
                raise RuntimeError(f"Meeting audio chunk could not be validated ({type(exc).__name__}).") from exc
            if not reason:
                valid.append({**chunk, "frameCount": frames})
                continue
            if path.is_file() and root in path.parents:
                quarantine = path.parent / "quarantine"
                quarantine.mkdir(parents=True, exist_ok=True)
                destination = quarantine / path.name
                if destination.exists():
                    destination = quarantine / f"{path.stem}-{chunk['id'][:8]}{path.suffix}"
                shutil.move(str(path), str(destination))
            self.store.quarantine_audio_chunk(meeting_id, str(chunk["id"]), reason=f"corrupt-chunk:{reason}")
        return valid

    @staticmethod
    def _microphone_chunk_plan(
        raw: list[dict[str, Any]], clean: list[dict[str, Any]], gaps: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
        """Fill holes in valid clean microphone PCM with the same clock's raw frames."""
        if not raw or not clean:
            return (clean, ("mic_clean",)) if clean else (raw, ("microphone",))

        # Half-open intervals use actual frames, including a partial last
        # checkpoint. The reported end time alone cannot prove coverage.
        spans = {}
        boundaries: set[int] = set()
        for source, chunks in (("mic_clean", clean), ("microphone", raw)):
            entries = []
            for chunk in sorted(chunks, key=lambda item: item["startedAtMs"]):
                first = int(chunk["startedAtMs"]) * 16
                last = first + int(chunk["frameCount"])
                boundaries.update((first, last))
                entries.append((first, last, chunk))
            spans[source] = entries

        gap_changes: dict[int, list[tuple[str, int]]] = {}
        for gap in gaps:
            source = gap["source"]
            if source not in spans:
                continue
            start, end = int(gap["startedAtMs"]) * 16, int(gap["endedAtMs"]) * 16
            if end > start:
                boundaries.update((start, end))
                gap_changes.setdefault(start, []).append((source, 1))
                gap_changes.setdefault(end, []).append((source, -1))
        selected: list[dict[str, Any]] = []
        used: set[str] = set()
        cursors = dict.fromkeys(spans, 0)
        active_gaps = dict.fromkeys(spans, 0)
        for start, end in pairwise(sorted(boundaries)):
            for source, delta in gap_changes.get(start, []):
                active_gaps[source] += delta
            # Prefer clean; a documented clean-input gap gives raw priority.
            order = (
                ("microphone", "mic_clean")
                if active_gaps["mic_clean"] and not active_gaps["microphone"]
                else ("mic_clean", "microphone")
            )
            for source in order:
                entries = spans[source]
                index = cursors[source]
                while index < len(entries) and entries[index][1] <= start:
                    index += 1
                cursors[source] = index
                if index == len(entries) or entries[index][0] > start:
                    continue
                first, _, chunk = entries[index]
                selected.append(
                    {
                        **chunk,
                        "startFrame": start,
                        "offsetFrames": start - first,
                        "frameCount": end - start,
                    }
                )
                used.add(source)
                break
        return selected, tuple(source for source in ("microphone", "mic_clean") if source in used)

    async def _create_provider_derivative(self, source_path: Path, *, source: str, transport: str) -> Path:
        """Create a task-owned provider upload derivative from lossless Meeting PCM."""
        ffmpeg = _mf().require_media_tool("ffmpeg")
        if transport == "webm_opus_task_derivative":
            suffix = "webm"
            args_builder = webm_opus_transcode_args
        elif transport == "mp3_task_derivative":
            suffix = "mp3"
            args_builder = mp3_transcode_args
        else:
            raise ValueError("Unsupported Meeting provider derivative transport.")
        destination = source_path.with_name(f".{source}.{uuid4().hex}.provider.{suffix}")
        args = args_builder(
            ffmpeg,
            source_path,
            destination,
            bitrate="64k",
            sample_rate=16_000,
            channels=1,
        )
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **_mf().hidden_subprocess_kwargs(),
        )
        try:
            _, stderr = await _mf().communicate_or_kill_on_cancel(
                process,
                max_stderr_bytes=1024 * 1024,
            )
        except asyncio.CancelledError:
            destination.unlink(missing_ok=True)
            raise
        if process.returncode != 0 or not destination.is_file() or destination.stat().st_size <= 0:
            destination.unlink(missing_ok=True)
            reason = stderr.decode("utf-8", errors="replace")[-800:]
            raise RuntimeError(f"Meeting provider {suffix.upper()} preparation failed: {reason}")
        return destination

    async def _prepare_microphone_track(self, meeting_id: str) -> dict[str, PreparedMeetingTrack]:
        # These workers move and write files. A retry or a deletion may start only
        # after they have ended, so a cancellation waits for them.
        raw = await to_thread_cancellation_barrier(self._validated_chunks, meeting_id, "microphone")
        clean = await to_thread_cancellation_barrier(self._validated_chunks, meeting_id, "mic_clean")
        if not raw and not clean:
            return {}
        gaps = await asyncio.to_thread(self.store.audio_gaps, meeting_id) if raw and clean else []
        chunks, inputs = self._microphone_chunk_plan(raw, clean, gaps)
        source = "mic_clean" if inputs == ("mic_clean",) else "microphone"
        track = await self._prepare_lossless_track(meeting_id, source, chunks)
        return {source: replace(track, input_sources=inputs)}

    async def _prepare_system_track(self, meeting_id: str) -> dict[str, PreparedMeetingTrack]:
        chunks = await to_thread_cancellation_barrier(self._validated_chunks, meeting_id, "system")
        return {"system": await self._prepare_lossless_track(meeting_id, "system", chunks)} if chunks else {}

    def _has_room_for_two_pcm_tracks(self) -> bool:
        try:
            return shutil.disk_usage(self.audio_root).free >= _PARALLEL_TRACKS_FREE_BYTES
        except OSError:
            return False

    def _start_provider_derivative(self, source_path: Path, *, source: str, transport: str) -> asyncio.Task[Path]:
        """Encode one upload beside other work. ``_settle_local_media`` owns an unused result."""
        task = asyncio.create_task(
            self._create_provider_derivative(source_path, source=source, transport=transport),
            name=f"meeting-provider-derivative-{source}",
        )
        self._provider_derivative_tasks[source] = task
        return task

    async def _prepare_captured_tracks(self, meeting_id: str) -> dict[str, PreparedMeetingTrack]:
        """Prepare microphone and system audio side by side, or in turn on a full disk."""
        if not await asyncio.to_thread(self._has_room_for_two_pcm_tracks):
            self._upload_transport = None  # An early upload would keep its PCM longer.
            return {**await self._prepare_microphone_track(meeting_id), **await self._prepare_system_track(meeting_id)}
        # Collect both outcomes, so that no encoder still writes when this run fails.
        results = await asyncio.gather(
            self._prepare_microphone_track(meeting_id), self._prepare_system_track(meeting_id), return_exceptions=True
        )
        tracks: dict[str, PreparedMeetingTrack] = {}
        for result in results:
            if isinstance(result, BaseException):
                raise result
            tracks.update(result)
        return tracks

    async def _prepare_lossless_track(
        self,
        meeting_id: str,
        source: str,
        chunks: list[dict[str, Any]],
    ) -> PreparedMeetingTrack:
        """Publish a verified FLAC working track and drop its full PCM copy."""
        wav_path, duration_ms, timeline_origin_ms = await to_thread_cancellation_barrier(
            self._concatenate_wav,
            meeting_id,
            source,
            chunks,
        )
        upload = None
        if self._upload_transport:
            # The encoder gets the same samples from this PCM as from the FLAC,
            # and no request starts before that FLAC is verified against it.
            upload = self._start_provider_derivative(
                wav_path, source="system" if source == "system" else "microphone", transport=self._upload_transport
            )
        expected = await to_thread_cancellation_barrier(self._pcm_wav_fingerprint, wav_path)
        track = await self._verified_working_flac(
            wav_path, wav_path.with_name(f"{source}.work.flac"), duration_ms, timeline_origin_ms, expected
        )
        # Checkpoint WAVs remain available until canonical readiness.
        if upload is None or upload.done():
            await to_thread_cancellation_barrier(wav_path.unlink)
        else:
            upload.add_done_callback(lambda _task: self._drop_pcm_copy(wav_path))
        return track

    @staticmethod
    def _drop_pcm_copy(path: Path) -> None:
        # Compaction removes a copy that another process still holds open.
        with suppress(OSError):
            path.unlink(missing_ok=True)

    async def _verified_working_flac(
        self,
        source_path: Path,
        destination: Path,
        duration_ms: int,
        timeline_origin_ms: int,
        expected: Mapping[str, Any],
        *,
        playback_mix_sha256: str | None = None,
    ) -> PreparedMeetingTrack:
        ffmpeg = _mf().require_media_tool("ffmpeg")
        ffprobe = _mf().require_media_tool("ffprobe")
        temporary = destination.with_name(f".{destination.stem}.{uuid4().hex}.partial{destination.suffix}")
        args = lossless_flac_track_args(ffmpeg, source_path, temporary)
        # Match the canonical mono s16le decoder used to fingerprint Opus.
        args[-1:-1] = ["-sample_fmt", "s16"]
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **_mf().hidden_subprocess_kwargs(),
        )
        replaced = False
        try:
            _, stderr = await _mf().communicate_or_kill_on_cancel(
                process,
                max_stderr_bytes=1024 * 1024,
            )
            if process.returncode != 0 or not temporary.is_file():
                reason = (stderr or b"").decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"Meeting lossless working-track encode failed: {reason}")
            await self._verify_audio_asset(
                ffprobe,
                temporary,
                expected_codec="flac",
                expected_streams=1,
            )
            decoded = await self._decoded_pcm_fingerprint(
                ffmpeg,
                temporary,
                stream_index=0,
            )
            if decoded["sampleCount"] != expected["sampleCount"] or decoded["pcmSha256"] != expected["pcmSha256"]:
                raise RuntimeError("Meeting lossless working track does not reproduce its source PCM.")
            temporary.replace(destination)
            replaced = True
            return PreparedMeetingTrack(
                path=destination,
                duration_ms=duration_ms,
                timeline_origin_ms=timeline_origin_ms,
                sample_count=int(expected["sampleCount"]),
                pcm_sha256=str(expected["pcmSha256"]),
                playback_mix_sha256=playback_mix_sha256,
            )
        except BaseException:
            if not replaced:
                temporary.unlink(missing_ok=True)
            raise

    async def _prepare_tracks_from_retained_archive(
        self,
        meeting_id: str,
        *,
        prefer_mix: bool = True,
    ) -> dict[str, PreparedMeetingTrack]:
        """Decode the retained mix, falling back to verified legacy FLAC streams."""
        assets = {item["kind"]: item for item in await asyncio.to_thread(self.store.audio_assets, meeting_id)}
        archive = assets.get("multitrack_flac")
        mix = assets.get("playback_mix")
        required_mics = (
            await asyncio.to_thread(self.store.required_microphone_sources, meeting_id)
            if archive or mix
            else frozenset()
        )
        if prefer_mix and archive and archive.get("equalityVerified"):
            prefer_mix = not await asyncio.to_thread(self._resumes_legacy_track_results, meeting_id)
        mix_path = None
        if mix is not None:
            try:
                if not mix_covers_sources(mix, assets.values(), required_microphone_sources=required_mics):
                    raise ValueError("The retained Meeting mix does not cover every recorded source.")
                mix_path = await asyncio.to_thread(retained_mix_path, self.audio_root, meeting_id, mix)
            except ValueError, FileNotFoundError:
                if not archive or not archive.get("equalityVerified"):
                    raise
            else:
                if prefer_mix or not archive or not archive.get("equalityVerified"):
                    return await self._prepare_retained_mix_track(mix, mix_path)
        if archive is None:
            return {}
        if not bool(archive.get("equalityVerified")):
            raise ValueError("The original lossless Meeting audio is no longer available for retranscription.")
        manifest = archive.get("trackManifest")
        if not isinstance(manifest, list) or not manifest:
            raise ValueError("The retained Meeting archive has no verified track manifest.")

        root = self.audio_root.resolve()
        archive_path = (root / str(archive.get("relativePath") or "")).resolve()
        expected_path = root / meeting_id / "final" / "meeting-tracks.mka"
        if archive_path != expected_path or root not in archive_path.parents or not archive_path.is_file():
            raise ValueError("The retained Meeting archive file is unavailable.")
        expected_sha256 = str(archive.get("sha256") or "").strip().lower()
        actual_sha256 = await asyncio.to_thread(self._sha256_file, archive_path)
        if not expected_sha256 or actual_sha256 != expected_sha256:
            raise RuntimeError("The retained Meeting archive checksum does not match.")

        entries = {
            str(item.get("source") or ""): item
            for item in manifest
            if isinstance(item, dict) and str(item.get("source") or "") in {"microphone", "mic_clean", "system"}
        }
        selected_sources: list[str] = []
        if not required_mics.issubset(entries):
            raise ValueError("The retained Meeting archive is missing microphone audio required for this timeline.")
        if len(required_mics) > 1:
            if self.store.audio_chunks(meeting_id, "microphone") and self.store.audio_chunks(meeting_id, "mic_clean"):
                return {}
            raise ValueError("This legacy Meeting needs both original microphone tracks for complete reprocessing.")
        if "microphone" in required_mics:
            selected_sources.append("microphone")
        elif "mic_clean" in entries:
            selected_sources.append("mic_clean")
        elif "microphone" in entries:
            selected_sources.append("microphone")
        if "system" in entries:
            selected_sources.append("system")
        if not selected_sources:
            raise ValueError("The retained Meeting archive has no transcribable audio tracks.")

        ffmpeg = _mf().require_media_tool("ffmpeg")
        ffprobe = _mf().require_media_tool("ffprobe")
        destination_dir = self.audio_root / meeting_id / "final"
        destination_dir.mkdir(parents=True, exist_ok=True)
        prepared: dict[str, PreparedMeetingTrack] = {}
        for source in selected_sources:
            item = entries[source]
            try:
                stream_index = int(item["streamIndex"])
                duration_ms = max(0, int(item["durationMs"]))
                timeline_origin_ms = max(0, int(item["timelineOriginMs"]))
                sample_count = max(0, int(item["sampleCount"]))
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise ValueError("The retained Meeting track manifest is invalid.") from exc
            pcm_sha256 = str(item.get("pcmSha256") or "").strip().lower()
            if (
                stream_index < 0
                or duration_ms <= 0
                or sample_count <= 0
                or not re.fullmatch(r"[0-9a-f]{64}", pcm_sha256)
                or not bool(item.get("equalityVerified"))
            ):
                raise ValueError("The retained Meeting track is not losslessly verified.")

            destination = destination_dir / f"{source}.work.flac"
            temporary = destination.with_name(f".{destination.stem}.{uuid4().hex}.partial{destination.suffix}")
            process = await asyncio.create_subprocess_exec(
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(archive_path),
                "-map",
                f"0:{stream_index}",
                "-c:a",
                "copy",
                str(temporary),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **_mf().hidden_subprocess_kwargs(),
            )
            replaced = False
            try:
                _, stderr = await _mf().communicate_or_kill_on_cancel(process, max_stderr_bytes=1024 * 1024)
                if process.returncode != 0 or not temporary.is_file():
                    reason = (stderr or b"").decode("utf-8", errors="replace")[-800:]
                    raise RuntimeError(f"Meeting archive track extraction failed ({source}): {reason}")
                await self._verify_audio_asset(
                    ffprobe,
                    temporary,
                    expected_codec="flac",
                    expected_streams=1,
                )
                decoded = await self._decoded_pcm_fingerprint(ffmpeg, temporary, stream_index=0)
                if int(decoded["sampleCount"]) != sample_count or str(decoded["pcmSha256"]) != pcm_sha256:
                    raise RuntimeError(f"Retained Meeting track PCM verification failed ({source}).")
                temporary.replace(destination)
                replaced = True
                prepared[source] = PreparedMeetingTrack(
                    path=destination,
                    duration_ms=duration_ms,
                    timeline_origin_ms=timeline_origin_ms,
                    sample_count=sample_count,
                    pcm_sha256=pcm_sha256,
                )
            except BaseException:
                if not replaced:
                    temporary.unlink(missing_ok=True)
                raise
        # Older Meetings may have only the archive. Build the timeline mix
        # from its verified tracks before the successful ready transition.
        if mix_path is None:
            mix = await self._consolidate_audio_assets(meeting_id, prepared)
            if prefer_mix:
                path = await asyncio.to_thread(retained_mix_path, self.audio_root, meeting_id, mix)
                return await self._prepare_retained_mix_track(mix, path)
        return prepared

    def _resumes_legacy_track_results(self, meeting_id: str) -> bool:
        """Keep already-paid isolated evidence when an older release stopped mid-reprocess."""
        meeting = self.store.get(meeting_id)
        if not full_reprocess_metadata(meeting):
            return False
        recovered = self.artifact_store.latest_recoverable_for_transcript(meeting_id)
        partial = self.artifact_store.latest_resumable_track_attempt(meeting_id)
        attempts = [bundle.attempt for bundle in (recovered, partial) if bundle is not None]
        head = self.artifact_store.get_head(meeting_id)
        artifact = self.artifact_store.get_artifact(head.artifact_id) if head else None
        if artifact:
            committed = self.artifact_store.get_attempt(artifact.attempt_id)
            if committed:
                attempts.append(committed)
        for attempt in attempts:
            if not self._attempt_belongs_to_current_reprocess(meeting, attempt):
                continue
            route = self.artifact_store.get_route_snapshot(attempt.id)
            if route is None or not self._route_snapshot_matches(
                route, self._frozen_meeting_route(meeting).snapshot_draft()
            ):
                continue
            results = self.artifact_store.list_track_stage_results(attempt.id)
            if results:
                return all(
                    item.source_track in {"microphone", "system"}
                    and not item.evidence.get("sourceAudio", {}).get("playbackMixSha256")
                    for item in results
                )
        return False

    async def _prepare_retained_mix_track(self, mix: dict[str, Any], path: Path) -> dict[str, PreparedMeetingTrack]:
        entry = mix["trackManifest"][0]
        source = entry["source"]
        track = await self._verified_working_flac(
            path,
            path.with_name(f"{source}.work.flac"),
            int(mix["durationMs"]),
            0,
            entry,
            playback_mix_sha256=mix["sha256"],
        )
        return {source: track}

    async def _extract_pcm_clips(self, clips: list[tuple[Path, int, int, Path]]) -> None:
        """Decode ``(source, start_ms, duration_ms, target)`` clips to canonical WAV files.

        A clip that starts behind the end of its source leaves a WAV without samples.
        """
        ffmpeg = _mf().require_media_tool("ffmpeg")
        for offset in range(0, len(clips), _CLIPS_PER_FFMPEG):
            batch = clips[offset : offset + _CLIPS_PER_FFMPEG]
            args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
            for source, start_ms, duration_ms, _target in batch:
                args += ["-ss", f"{start_ms / 1000:.3f}", "-t", f"{duration_ms / 1000:.3f}", "-i", str(source)]
            for index, (*_, target) in enumerate(batch):
                args += ["-map", f"{index}:a:0", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"]
                args += ["-f", "wav", str(target)]
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **_mf().hidden_subprocess_kwargs(),
            )
            _, stderr = await _mf().communicate_or_kill_on_cancel(process, max_stderr_bytes=64 * 1024)
            if process.returncode != 0 or not all(target.is_file() for *_, target in batch):
                reason = (stderr or b"").decode("utf-8", errors="replace")[-400:]
                raise RuntimeError(
                    "A retained speaker sample could not be decoded" + (f": {reason}" if reason else ".")
                )

    async def _coerce_prepared_track(
        self,
        value: PreparedMeetingTrack | tuple[Path, int, int],
    ) -> PreparedMeetingTrack:
        """Keep focused archive tests/backward callers compatible with WAV tuples."""
        if isinstance(value, PreparedMeetingTrack):
            return value
        path, duration_ms, timeline_origin_ms = value
        fingerprint = await asyncio.to_thread(self._pcm_wav_fingerprint, path)
        return PreparedMeetingTrack(
            path=path,
            duration_ms=int(duration_ms),
            timeline_origin_ms=int(timeline_origin_ms),
            sample_count=int(fingerprint["sampleCount"]),
            pcm_sha256=str(fingerprint["pcmSha256"]),
        )

    async def _consolidate_audio_assets(
        self,
        meeting_id: str,
        tracks: Mapping[str, PreparedMeetingTrack | tuple[Path, int, int]],
    ) -> dict[str, Any]:
        ffmpeg = _mf().require_media_tool("ffmpeg")
        ffprobe = _mf().require_media_tool("ffprobe")
        root = self.audio_root.resolve()
        destination_dir = root / meeting_id / "final"
        if destination_dir.resolve() != destination_dir or destination_dir.parent.parent != root:
            raise ValueError("Invalid Meeting audio destination.")
        destination_dir.mkdir(parents=True, exist_ok=True)
        microphone = "mic_clean" if "mic_clean" in tracks else "microphone"
        selected = {
            source: await self._coerce_prepared_track(tracks[source])
            for source in (microphone, "system")
            if source in tracks
        }
        if not selected:
            raise ValueError("No supported Meeting tracks are available for playback.")
        destination = destination_dir / "playback.opus"
        temporary = destination.with_name(f".playback.{uuid4().hex}.partial.opus")
        args = meeting_opus_playback_args(
            ffmpeg,
            [track.path for track in selected.values()],
            temporary,
            timeline_origins_ms=[track.timeline_origin_ms for track in selected.values()],
        )
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                **_mf().hidden_subprocess_kwargs(),
            )
            _, stderr = await _mf().communicate_or_kill_on_cancel(process, max_stderr_bytes=1024 * 1024)
            if process.returncode != 0:
                reason = (stderr or b"").decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"Meeting playback mix encoding failed: {reason}")
            probe = await self._verify_audio_asset(ffprobe, temporary, expected_codec="opus", expected_streams=1)
            fingerprint = await self._decoded_pcm_fingerprint(ffmpeg, temporary, stream_index=0)
            end_ms = max(track.timeline_origin_ms + track.duration_ms for track in selected.values())
            end_sample = max(track.timeline_origin_ms * 16 + track.sample_count for track in selected.values())
            if int(probe["durationMs"]) + 40 < end_ms or int(fingerprint["sampleCount"]) < end_sample:
                raise RuntimeError("Meeting playback does not cover the durable meeting timeline.")
            digest = await to_thread_cancellation_barrier(self._sha256_file, temporary, sync=True)
            stream = probe["streams"][0]
            manifest = {
                **stream,
                **fingerprint,
                "source": "mixed" if len(selected) > 1 else next(iter(selected)),
                "inputSources": [
                    physical for key, track in selected.items() for physical in (track.input_sources or (key,))
                ],
                "streamIndex": 0,
                "timelineOriginMs": 0,
                "durationMs": int(probe["durationMs"]),
                "equalityVerified": False,
            }
            temporary.replace(destination)
            return await to_thread_cancellation_barrier(
                self.store.add_audio_asset,
                meeting_id,
                kind="playback_mix",
                relative_path=destination.relative_to(root).as_posix(),
                codec="opus",
                sample_rate=int(stream["sampleRate"]),
                channels=int(stream["channels"]),
                duration_ms=int(probe["durationMs"]),
                byte_size=destination.stat().st_size,
                sha256=digest,
                track_manifest=[manifest],
            )
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _pcm_wav_fingerprint(path: Path) -> dict[str, Any]:
        digest = hashlib.sha256()
        with wave.open(str(path), "rb") as source:
            if (
                source.getcomptype() != "NONE"
                or source.getnchannels() != 1
                or source.getsampwidth() != 2
                or source.getframerate() != 16_000
            ):
                raise RuntimeError("Meeting archive source must be canonical 16-kHz mono s16le WAV.")
            sample_count = source.getnframes()
            if sample_count <= 0:
                raise RuntimeError("Meeting archive source contains no PCM samples.")
            remaining = sample_count
            while remaining > 0:
                frames = source.readframes(min(remaining, 64 * 1024))
                if not frames:
                    raise RuntimeError("Meeting archive source ended before its declared sample count.")
                digest.update(frames)
                remaining -= len(frames) // 2
        return {"sampleCount": sample_count, "pcmSha256": digest.hexdigest()}

    async def _decoded_pcm_fingerprint(
        self,
        ffmpeg: str,
        path: Path,
        *,
        stream_index: int,
    ) -> dict[str, Any]:
        process = await asyncio.create_subprocess_exec(
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            str(path),
            "-map",
            f"0:a:{stream_index}",
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_mf().hidden_subprocess_kwargs(),
        )
        digest = hashlib.sha256()
        byte_count = 0

        async def drain_pcm() -> None:
            nonlocal byte_count
            if process.stdout is None:
                raise RuntimeError("Meeting PCM verification has no decoder output pipe.")
            while True:
                chunk = await process.stdout.read(64 * 1024)
                if not chunk:
                    return
                digest.update(chunk)
                byte_count += len(chunk)

        pcm_task = asyncio.create_task(drain_pcm())
        stderr_task = asyncio.create_task(_mf().read_stream_limited(process.stderr, max_bytes=1024 * 1024))
        try:
            _, stderr, _ = await asyncio.gather(
                pcm_task,
                stderr_task,
                process.wait(),
            )
        except BaseException:
            with suppress(ProcessLookupError, AttributeError):
                process.kill()
            try:
                await process.wait()
            except Exception as exc:
                logger.debug("Meeting PCM decoder cleanup wait failed: {}", type(exc).__name__)
            for task in (pcm_task, stderr_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(pcm_task, stderr_task, return_exceptions=True)
            raise
        if process.returncode != 0:
            reason = (stderr or b"").decode("utf-8", errors="replace")[-800:]
            raise RuntimeError(f"Meeting PCM equality decode failed: {reason}")
        if byte_count <= 0 or byte_count % 2:
            raise RuntimeError("Meeting PCM equality decode returned invalid s16le data.")
        return {"sampleCount": byte_count // 2, "pcmSha256": digest.hexdigest()}

    @staticmethod
    def _positive_seconds(value: Any) -> float | None:
        try:
            seconds = float(value)
        except TypeError, ValueError, OverflowError:
            return None
        return seconds if seconds > 0.0 and seconds < float("inf") else None

    async def _verify_audio_asset(
        self,
        ffprobe: str,
        path: Path,
        *,
        expected_codec: str,
        expected_streams: int,
    ) -> dict[str, Any]:
        if not path.is_file() or path.stat().st_size <= 0:
            raise RuntimeError("Meeting audio consolidation produced an empty output.")
        process = await asyncio.create_subprocess_exec(
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=index,codec_type,codec_name,sample_rate,channels,duration:format=duration",
            "-of",
            "json",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_mf().hidden_subprocess_kwargs(),
        )
        stdout, stderr = await _mf().communicate_or_kill_on_cancel(
            process,
            max_stdout_bytes=1024 * 1024,
            max_stderr_bytes=1024 * 1024,
        )
        if process.returncode != 0:
            reason = (stderr or b"").decode("utf-8", errors="replace")[-800:]
            raise RuntimeError(f"Meeting audio verification failed: {reason}")
        try:
            payload = json.loads((stdout or b"").decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Meeting audio verification returned invalid ffprobe JSON.") from exc
        raw_streams = payload.get("streams") if isinstance(payload, dict) else None
        audio_streams = [
            item
            for item in (raw_streams if isinstance(raw_streams, list) else [])
            if isinstance(item, dict) and item.get("codec_type") == "audio"
        ]
        if len(audio_streams) != expected_streams:
            raise RuntimeError(
                f"Meeting audio verification expected {expected_streams} stream(s), found {len(audio_streams)}."
            )
        normalized_streams: list[dict[str, Any]] = []
        for expected_index, stream in enumerate(audio_streams):
            try:
                stream_index = int(stream["index"])
                sample_rate = int(stream["sample_rate"])
                channels = int(stream["channels"])
            except (KeyError, TypeError, ValueError, OverflowError) as exc:
                raise RuntimeError("Meeting audio verification found invalid stream metadata.") from exc
            codec = str(stream.get("codec_name") or "").strip().lower()
            if stream_index != expected_index:
                raise RuntimeError("Meeting audio verification found an unexpected stream map order.")
            if codec != expected_codec:
                raise RuntimeError(f"Meeting audio verification expected {expected_codec}, found {codec or 'unknown'}.")
            if channels != 1:
                raise RuntimeError("Meeting audio archive tracks must remain mono.")
            if codec == "flac" and sample_rate != 16_000:
                raise RuntimeError("Meeting FLAC archive tracks must remain at 16 kHz.")
            if codec == "opus" and sample_rate not in {16_000, 48_000}:
                raise RuntimeError("Meeting Opus playback reported an unsupported sample rate.")
            normalized_streams.append(
                {
                    "codec": codec,
                    "sampleRate": sample_rate,
                    "channels": channels,
                }
            )
        format_info = payload.get("format") if isinstance(payload, dict) else None
        duration_seconds = self._positive_seconds(
            format_info.get("duration") if isinstance(format_info, dict) else None
        )
        if duration_seconds is None:
            stream_durations = [self._positive_seconds(item.get("duration")) for item in audio_streams]
            duration_seconds = max(
                (value for value in stream_durations if value is not None),
                default=None,
            )
        if duration_seconds is None:
            raise RuntimeError("Meeting audio verification found no positive duration.")
        return {
            "durationMs": max(1, round(duration_seconds * 1000)),
            "streams": normalized_streams,
        }

    @staticmethod
    def _sha256_file(path: Path, *, sync: bool = False) -> str:
        digest = hashlib.sha256()
        with path.open("r+b" if sync else "rb") as handle:
            if sync:
                os.fsync(handle.fileno())
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _concatenate_wav(
        self,
        meeting_id: str,
        source: str,
        chunks: list[dict[str, Any]],
    ) -> tuple[Path, int, int]:
        destination_dir = self.audio_root / meeting_id / "final"
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / f"{source}.wav"
        temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.part")
        params: tuple[int, int, int] | None = None
        total_frames = 0
        timeline_origin_ms = min(int(chunk.get("startedAtMs", 0)) for chunk in chunks)
        timeline_cursor_ms = timeline_origin_ms
        try:
            with wave.open(str(temporary), "wb") as output:
                for chunk in chunks:
                    path = self.audio_root / str(chunk["relativePath"])
                    with wave.open(str(path), "rb") as source_wave:
                        current = (source_wave.getnchannels(), source_wave.getsampwidth(), source_wave.getframerate())
                        if params is None:
                            params = current
                            output.setnchannels(current[0])
                            output.setsampwidth(current[1])
                            output.setframerate(current[2])
                        elif params != current:
                            raise ValueError(f"Meeting {source} chunks do not share one PCM format.")
                        chunk_start_ms = int(chunk.get("startedAtMs", timeline_cursor_ms))
                        if "startFrame" in chunk:
                            silence_frames = int(chunk["startFrame"]) - timeline_origin_ms * 16 - total_frames
                            source_wave.setpos(int(chunk["offsetFrames"]))
                        else:
                            silence_frames = round((chunk_start_ms - timeline_cursor_ms) * current[2] / 1000)
                        if silence_frames > 0:
                            output.writeframes(b"\0" * silence_frames * current[0] * current[1])
                            total_frames += silence_frames
                        frame_count = int(chunk.get("frameCount", source_wave.getnframes()))
                        pcm = source_wave.readframes(frame_count)
                        if len(pcm) != frame_count * current[0] * current[1]:
                            raise ValueError(f"Meeting {source} chunk ended before its declared sample count.")
                        output.writeframes(pcm)
                        total_frames += frame_count
                        timeline_cursor_ms = max(
                            int(chunk.get("endedAtMs", chunk_start_ms)),
                            chunk_start_ms + round(frame_count * 1000 / current[2]),
                        )
            if params is None or total_frames == 0:
                raise ValueError(f"Meeting {source} audio is empty.")
            temporary.replace(destination)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return destination, round(total_frames * 1000 / params[2]), timeline_origin_ms

    @staticmethod
    def _cross_track_segments_are_echoes(microphone: StageUnit, system: StageUnit) -> bool:
        """Compare only overlapping, positive-duration intervals from the sweep."""
        overlap = min(microphone.end_ms, system.end_ms) - max(microphone.start_ms, system.start_ms)
        shorter = min(microphone.end_ms - microphone.start_ms, system.end_ms - system.start_ms)
        if overlap / shorter < 0.65:
            return False
        normalized = re.sub(r"[^\w]+", " ", microphone.text.lower()).strip()
        if len(normalized) < 8:
            return False
        other = re.sub(r"[^\w]+", " ", system.text.lower()).strip()
        if normalized == other:
            return True
        # Both quick ratios are upper bounds, so different texts stop early.
        matcher = SequenceMatcher(None, normalized, other)
        return matcher.real_quick_ratio() >= 0.92 and matcher.quick_ratio() >= 0.92 and matcher.ratio() >= 0.92

    @classmethod
    def _remove_cross_track_echoes(cls, segments: list[StageUnit]) -> list[StageUnit]:
        """Keep original evidence and order, dropping only microphone echoes."""
        sources = {unit.source_track for unit in segments}
        if not {"microphone", "system"} <= sources:
            return segments

        # Ends (False) precede starts (True) so touching intervals never match.
        events: list[tuple[int, bool, int]] = []
        for index, unit in enumerate(segments):
            if unit.source_track in {"microphone", "system"} and unit.start_ms < unit.end_ms:
                events.append((unit.start_ms, True, index))
                events.append((unit.end_ms, False, index))

        microphones: dict[int, StageUnit] = {}
        systems: dict[int, StageUnit] = {}
        echoes: set[int] = set()
        events.sort()
        for _, starting, index in events:
            unit = segments[index]
            is_mic = unit.source_track == "microphone"
            active = microphones if is_mic else systems
            if not starting:
                active.pop(index, None)
            elif is_mic:
                if any(cls._cross_track_segments_are_echoes(unit, system) for system in systems.values()):
                    echoes.add(index)
                else:
                    microphones[index] = unit
            else:
                for mic_index, microphone in microphones.items():
                    if mic_index not in echoes and cls._cross_track_segments_are_echoes(microphone, unit):
                        echoes.add(mic_index)
                systems[index] = unit

        return [unit for index, unit in enumerate(segments) if index not in echoes]
