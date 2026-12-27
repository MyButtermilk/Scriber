"""Meeting capture ownership, processing components, and reprocessing helpers for src.web_api."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from src.api.voice_component_routes import VoiceEnrollmentCapturePort
from src.core.error_taxonomy import ErrorCategory
from src.core.provider_errors import ProviderUserError
from src.core.ws_contracts import meeting_live_status_event, meeting_state_event
from src.data.audio_admission_store import AudioAdmissionClaim
from src.data.meeting_store import MeetingStore
from src.data.meeting_store_models import meeting_owns_audio
from src.meeting_audio_retention import mix_covers_sources, retained_mix_path, retained_mix_source
from src.runtime.audio_admission import AudioAdmissionLossHandler, AudioAdmissionOwner
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.support_bundle import redact_text


def _wa() -> Any:
    return sys.modules["src.web_api"]


@dataclass(slots=True)
class _MeetingProcessingReservation:
    """One reserved worker whose gate opens only after durable admission."""

    start_gate: asyncio.Event
    task: asyncio.Task | None

    @property
    def opened(self) -> bool:
        return self.start_gate.is_set()

    def open(self) -> None:
        self.start_gate.set()

    async def cancel_before_start(self) -> None:
        if self.opened or self.task is None:
            return
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


@dataclass
class _MeetingCaptureOwnership:
    """Resources acquired while a Meeting capture request is not committed."""

    failure_state: Literal["capture_failed", "interrupted"]
    meeting_id: str = ""
    capture_id: str = ""
    native_capture_started: bool = False
    recorder: Any | None = None
    live_transcriber: Any | None = None
    resume_prewarm: bool = False
    loss_requested: bool = False
    cleanup_complete: bool = False
    capture_start_ns: int = field(default_factory=time.monotonic_ns, init=False, repr=False)
    identity_settled: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    setup_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    cleanup_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def check_admission(self, stage: str) -> None:
        if self.loss_requested:
            raise _MeetingCaptureSetupError.admission_lost(stage)

    async def request_native_capture(
        self, command: Literal["audioMeetingStart", "audioMeetingResume"], payload: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], asyncio.CancelledError | None]:
        """Under setup_lock, remember a late native success before propagating cancellation."""
        requested_ns = time.monotonic_ns()
        response, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(_wa().call_shell_ipc, command, payload, timeout_seconds=4.0)
        )
        native = response.get("payload") if isinstance(response.get("payload"), dict) else {}
        if response.get("success"):
            # A resumed native producer may reuse its capture id. Device events
            # received before its start still belong to the previous producer.
            self.capture_start_ns = requested_ns
            self.capture_id = str(native.get("captureId") or "")
            self.native_capture_started = True
        return response, native, pending_cancel


class _MeetingCaptureSetupError(RuntimeError):
    def __init__(self, *, status: int, code: str, message: str):
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)

    @classmethod
    def admission_lost(cls, stage: str) -> _MeetingCaptureSetupError:
        return cls(status=503, code="audio_admission_lost", message=f"Native audio ownership changed {stage}.")


class _MeetingCaptureCleanupIncomplete(RuntimeError):
    """Native producer or durable recorder cleanup is not yet confirmed."""


_MEETING_NATIVE_CAPTURE_SOURCES = frozenset({"microphone", "system", "mic_clean"})


def _validated_meeting_native_capture_payload(
    payload: Mapping[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    """Validate the private three-pipe contract before recording can commit."""

    capture_id = str(payload.get("captureId") or "").strip()
    try:
        sample_rate = int(payload.get("sampleRate") or 0)
        frame_duration_ms = int(payload.get("frameDurationMs") or 0)
    except TypeError, ValueError:
        sample_rate = 0
        frame_duration_ms = 0
    raw_sources = payload.get("sources")
    sources = raw_sources if isinstance(raw_sources, list) else []
    source_names: set[str] = set()
    frame_pipes: set[str] = set()
    valid_sources: list[dict[str, Any]] = []
    for item in sources:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "").strip()
        frame_pipe = str(item.get("framePipe") or "").strip()
        if (
            source not in _MEETING_NATIVE_CAPTURE_SOURCES
            or source in source_names
            or not frame_pipe
            or frame_pipe in frame_pipes
        ):
            continue
        source_names.add(source)
        frame_pipes.add(frame_pipe)
        valid_sources.append(item)
    if (
        not capture_id
        or len(capture_id) > 160
        or sample_rate != 16_000
        or frame_duration_ms != 10
        or len(sources) != len(_MEETING_NATIVE_CAPTURE_SOURCES)
        or source_names != _MEETING_NATIVE_CAPTURE_SOURCES
        or len(valid_sources) != len(_MEETING_NATIVE_CAPTURE_SOURCES)
    ):
        raise _MeetingCaptureSetupError(
            status=503,
            code="native_capture_contract_invalid",
            message=("Native meeting capture returned an incomplete audio stream contract. No recording was started."),
        )
    return capture_id, valid_sources


def _meeting_recorder_stop_failure(
    exc: BaseException,
    snapshot: Mapping[str, Any] | None,
) -> tuple[str, str]:
    """Return a bounded, user-visible failure for a recorder join failure."""

    reader_timed_out = (
        any(
            isinstance(stats, Mapping) and str(stats.get("errorCode") or "") == "reader_stop_timeout"
            for stats in (snapshot or {}).values()
        )
        or "did not stop before the timeout" in str(exc).lower()
    )
    if reader_timed_out:
        return (
            "meeting_recorder_stop_timeout",
            "Meeting audio readers did not stop before the cleanup deadline. "
            "Durable audio recorded so far was preserved for recovery.",
        )
    return (
        "meeting_recorder_stop_failed",
        "Meeting audio cleanup failed after native capture ended. "
        "Durable audio recorded so far was preserved for recovery.",
    )


def _meeting_live_preview_metadata(
    meeting: dict[str, Any],
    *,
    degraded: bool,
    error_code: str,
) -> dict[str, Any]:
    if not _wa()._meeting_live_preview_enabled(meeting):
        return {
            "status": "disabled",
            "provider": "",
            "model": "",
            "errorCode": "",
        }
    provider = str(meeting.get("liveProvider") or "soniox")
    return {
        "status": "degraded" if degraded else "connected",
        "provider": provider,
        "model": (_wa().Config.SONIOX_RT_MODEL if provider.strip().lower() == "soniox" else provider),
        "errorCode": error_code if degraded else "",
    }


def _nonnegative_processing_count(value: Any) -> int:
    """Normalize local processing counters without trusting persisted JSON."""

    try:
        return min(2_147_483_647, max(0, int(value or 0)))
    except TypeError, ValueError:
        return 0


def _meeting_smart_turn_session_evidence(
    live_snapshot: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Project one live snapshot to privacy-minimal Smart Turn evidence."""

    streams = live_snapshot.get("streams")
    microphone = streams.get("microphone") if isinstance(streams, Mapping) else None
    smart_turn = microphone.get("smartTurn") if isinstance(microphone, Mapping) else None
    if not isinstance(smart_turn, Mapping):
        return None
    return {
        "enabled": bool(smart_turn.get("enabled")),
        "engine": str(smart_turn.get("engine") or "").strip()[:80],
        "model": str(smart_turn.get("model") or "").strip()[:80],
        "analyses": _nonnegative_processing_count(smart_turn.get("analyses")),
        "incompleteTurns": _nonnegative_processing_count(smart_turn.get("incompleteTurns")),
        "failures": _nonnegative_processing_count(smart_turn.get("failures")),
    }


def _merge_meeting_live_processing_aggregate(
    capture_metadata: dict[str, Any],
    live_snapshot: Mapping[str, Any],
) -> None:
    """Keep all-session Smart Turn usage when detailed sessions are trimmed.

    The aggregate deliberately excludes audio, transcript text, probabilities,
    latency samples, timestamps, and participant data.  It exists solely so a
    long pause/resume Meeting cannot later claim that a model was not used just
    because the oldest detailed session aged out of the bounded list.
    """

    evidence = _meeting_smart_turn_session_evidence(live_snapshot)
    if evidence is None:
        return
    current = capture_metadata.get("liveProcessingAggregate")
    smart_turn = current.get("smartTurn") if isinstance(current, Mapping) else None
    if not isinstance(smart_turn, Mapping):
        smart_turn = {}
    capture_metadata["liveProcessingAggregate"] = {
        "schemaVersion": 1,
        "smartTurn": {
            "enabledSeen": bool(smart_turn.get("enabledSeen")) or bool(evidence["enabled"]),
            "engine": str(smart_turn.get("engine") or evidence["engine"])[:80],
            "model": str(smart_turn.get("model") or evidence["model"])[:80],
            "analyses": _nonnegative_processing_count(
                _nonnegative_processing_count(smart_turn.get("analyses")) + evidence["analyses"]
            ),
            "incompleteTurns": _nonnegative_processing_count(
                _nonnegative_processing_count(smart_turn.get("incompleteTurns")) + evidence["incompleteTurns"]
            ),
            "failures": _nonnegative_processing_count(
                _nonnegative_processing_count(smart_turn.get("failures")) + evidence["failures"]
            ),
        },
    }


def _meeting_native_stop_snapshot(native_payload: dict[str, Any]) -> dict[str, Any]:
    sidecar = native_payload.get("sidecar")
    if not isinstance(sidecar, dict):
        return {}
    relay = sidecar.get("relay")
    if not isinstance(relay, dict):
        relay = sidecar
    snapshot: dict[str, Any] = {}
    for key in ("framesProcessed", "bytesForwarded", "sidecarUptimeMs"):
        value = relay.get(key)
        if isinstance(value, int) and value >= 0:
            snapshot[key] = value
    snapshot["relayHealthy"] = not bool(relay.get("relayError"))
    raw_metrics = relay.get("aecMetrics")
    if isinstance(raw_metrics, dict):
        metrics: dict[str, Any] = {
            "measurement": "render-active-raw-to-clean-energy-ratio",
        }
        for key in ("renderActiveFrames", "renderActiveDurationMs"):
            value = raw_metrics.get(key)
            if isinstance(value, int) and value >= 0:
                metrics[key] = value
        for key in ("renderEnergy", "rawMicEnergy", "cleanMicEnergy", "echoReductionDb"):
            value = raw_metrics.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                metrics[key] = round(float(value), 6)
        snapshot["aecMetrics"] = metrics
    return snapshot


def _meeting_processing_components(
    detail: dict[str, Any],
    *,
    final_route: dict[str, Any] | None = None,
    track_results: Sequence[Any] = (),
    track_derivations: Sequence[Any] = (),
) -> dict[str, dict[str, Any]]:
    """Describe components that actually processed this Meeting.

    Settings express intent; the durable live-session snapshots and canonical
    artifact evidence express what really happened.  Technical details must
    never turn a requested-but-unavailable model into a claimed processing
    step.
    """

    local_derivation = next(
        (
            item
            for item in track_derivations
            if str(getattr(item, "derivation_kind", "")) == "local_speaker_diarization"
        ),
        None,
    )
    local_diarization = local_derivation is not None
    native_diarization = any(
        bool((getattr(item, "evidence", {}) or {}).get("nativeSpeakerEvidence"))
        for item in track_results
        if isinstance(getattr(item, "evidence", {}), dict)
    )
    if local_diarization:
        local_evidence = getattr(local_derivation, "evidence", {})
        if not isinstance(local_evidence, dict):
            local_evidence = {}
        engine = str(local_evidence.get("engine") or "Sherpa-ONNX")
        if engine.casefold() == "sherpa-onnx":
            engine = "Sherpa-ONNX"
        engine_version = str(local_evidence.get("engineVersion") or "").strip()
        diarization = {
            "used": True,
            "engine": f"{engine} {engine_version}".strip(),
            "model": str(local_evidence.get("model") or "Model not recorded"),
            "mode": "local_fallback",
        }
    elif native_diarization:
        diarization = {
            "used": True,
            "engine": str((final_route or {}).get("provider") or detail.get("finalProvider") or "Provider"),
            "model": str((final_route or {}).get("model") or "Provider diarization"),
            "mode": "provider_native",
        }
    else:
        diarization = {
            "used": False,
            "engine": "",
            "model": "",
            "mode": "not_used",
        }

    vad_used = False
    vad_engine = ""
    vad_model = ""
    for item in track_results:
        evidence = getattr(item, "evidence", {})
        if not isinstance(evidence, dict):
            continue
        processing = evidence.get("processingComponents")
        vad = processing.get("vad") if isinstance(processing, dict) else None
        if bool(evidence.get("sileroVadUsed")):
            vad_used = True
            vad_engine = "Silero"
            vad_model = str(evidence.get("sileroVadModel") or "Silero VAD")
            break
        if isinstance(vad, dict) and bool(vad.get("used")):
            vad_used = True
            vad_engine = str(vad.get("engine") or "Voice activity detector")
            vad_model = str(vad.get("model") or "Model not recorded")
            break
    vad = {
        "used": vad_used,
        "engine": vad_engine if vad_used else "",
        "model": vad_model if vad_used else "",
        "mode": "audio_segmentation" if vad_used else "not_used",
    }

    requested_turn = bool(
        detail.get("smartTurnEnabled")
        and detail.get("transcriptionMode") == "live_final"
        and detail.get("origin") != "imported"
    )
    analyses = 0
    failures = 0
    analyzer_seen = False
    turn_engine = ""
    turn_model = ""
    metadata = detail.get("captureMetadata")
    aggregate = metadata.get("liveProcessingAggregate") if isinstance(metadata, dict) else None
    smart_turn_aggregate = (
        aggregate.get("smartTurn") if isinstance(aggregate, dict) and aggregate.get("schemaVersion") == 1 else None
    )
    if isinstance(smart_turn_aggregate, dict):
        analyzer_seen = bool(smart_turn_aggregate.get("enabledSeen"))
        turn_engine = str(smart_turn_aggregate.get("engine") or "")
        turn_model = str(smart_turn_aggregate.get("model") or "")
        analyses = _nonnegative_processing_count(smart_turn_aggregate.get("analyses"))
        failures = _nonnegative_processing_count(smart_turn_aggregate.get("failures"))
    sessions = metadata.get("liveTranscriptionSessions") if isinstance(metadata, dict) else None
    if not isinstance(smart_turn_aggregate, dict) and isinstance(sessions, list):
        for session in sessions:
            streams = session.get("streams") if isinstance(session, dict) else None
            if not isinstance(streams, dict):
                continue
            microphone = streams.get("microphone")
            smart_turn = microphone.get("smartTurn") if isinstance(microphone, dict) else None
            if not isinstance(smart_turn, dict):
                continue
            analyzer_seen = analyzer_seen or bool(smart_turn.get("enabled"))
            if not turn_engine:
                turn_engine = str(smart_turn.get("engine") or "")
            if not turn_model:
                turn_model = str(smart_turn.get("model") or "")
            analyses += _nonnegative_processing_count(smart_turn.get("analyses"))
            failures += _nonnegative_processing_count(smart_turn.get("failures"))
    smart_turn_used = analyses > 0
    if smart_turn_used:
        turn_mode = "live_preview_boundaries"
    elif not requested_turn:
        turn_mode = "not_requested"
    elif failures > 0:
        turn_mode = "failed_or_unavailable"
    elif analyzer_seen:
        turn_mode = "ready_no_completed_turns"
    else:
        turn_mode = "no_live_session_evidence"
    turn_detection = {
        "used": smart_turn_used,
        "engine": (turn_engine or ("Engine not recorded" if smart_turn_used else "")),
        "model": (turn_model or ("Version not recorded" if smart_turn_used else "")),
        "mode": turn_mode,
        "analysisCount": analyses,
        "failureCount": failures,
    }
    return {
        "diarization": diarization,
        "vad": vad,
        "turnDetection": turn_detection,
    }


async def _speaker_library_runtime_status(
    controller: Any,
) -> tuple[bool, str]:
    """Return the current durable Voice Library readiness without trusting UI state."""

    if not bool(_wa().Config.VOICEPRINT_LIBRARY_OPT_IN):
        return False, "Turn on Voice Library in Meeting settings first."
    store = getattr(controller, "_meeting_store", None)
    durable_gate = getattr(store, "speaker_library_enabled", None)
    if not callable(durable_gate):
        return False, "Voice Library storage is unavailable in this Scriber copy."
    try:
        if not bool(await asyncio.to_thread(durable_gate)):
            return False, "Turn on Voice Library in Meeting settings first."
    except Exception:
        return False, "Voice Library storage could not be checked."
    model = getattr(controller, "_speaker_model", None)
    status = getattr(model, "status", None)
    if not callable(status):
        return False, "Install the local Voice Library model in Meeting settings first."
    try:
        model_status = await asyncio.to_thread(status)
    except Exception:
        return False, "The local Voice Library model could not be checked."
    if not isinstance(model_status, dict) or not bool(model_status.get("installed")):
        return False, "Install the local Voice Library model in Meeting settings first."
    return True, ""


def _meeting_audio_asset_is_present(
    detail: Mapping[str, Any],
    asset: Mapping[str, Any] | None,
) -> bool:
    """Validate a persisted Meeting asset path without accepting a frontend path."""

    if not isinstance(asset, Mapping):
        return False
    meeting_id = str(detail.get("id") or "").strip()
    relative_path = str(asset.get("relativePath") or "").strip()
    filename = {
        "multitrack_flac": "meeting-tracks.mka",
        "playback_microphone": "microphone.opus",
        "playback_system": "system.opus",
    }.get(str(asset.get("kind") or ""))
    if not re.fullmatch(r"[0-9a-f]{32}", meeting_id) or not filename or not relative_path:
        return False
    try:
        meetings_root = (_wa().data_dir() / "meetings").resolve()
        candidate = (meetings_root / Path(relative_path)).resolve()
        if candidate != meetings_root / meeting_id / "final" / filename:
            return False
        stat = candidate.stat()
        expected_bytes = int(asset.get("byteSize") or 0)
        return candidate.is_file() and stat.st_size > 0 and (expected_bytes <= 0 or stat.st_size == expected_bytes)
    except OSError, TypeError, ValueError:
        return False


def _meeting_playback_asset_is_present(
    detail: Mapping[str, Any],
    asset: Mapping[str, Any] | None,
) -> bool:
    """Require complete persisted integrity metadata for speaker playback.

    The capability response is only an admission hint; the finalizer still
    recomputes the SHA-256 immediately before local inference.  Requiring the
    canonical digest shape and exact byte size here prevents the UI from
    advertising speaker refresh for legacy or incomplete asset rows.
    """

    if not isinstance(asset, Mapping):
        return False
    try:
        byte_size = int(asset.get("byteSize") or 0)
    except TypeError, ValueError:
        return False
    digest = str(asset.get("sha256") or "").strip().lower()
    return (
        byte_size > 0 and bool(re.fullmatch(r"[0-9a-f]{64}", digest)) and _meeting_audio_asset_is_present(detail, asset)
    )


def _lossless_meeting_track_ends(
    archive: Mapping[str, Any] | None,
    required_microphone_sources: frozenset[str],
) -> list[int]:
    """Return each verified FLAC stream's end on the Meeting clock."""

    if not isinstance(archive, Mapping):
        return []
    manifest = archive.get("trackManifest")
    if not isinstance(manifest, list) or not manifest or len(required_microphone_sources) > 1:
        return []
    track_ends: list[int] = []
    stream_indexes: set[int] = set()
    sources: set[str] = set()
    supported_sources = {"microphone", "mic_clean", "system"}
    for item in manifest:
        if not isinstance(item, dict):
            return []
        try:
            stream_index = int(item.get("streamIndex"))
            origin_ms = int(item.get("timelineOriginMs", 0))
            duration_ms = int(item.get("durationMs"))
            sample_count = int(item.get("sampleCount"))
        except TypeError, ValueError:
            return []
        if (
            stream_index < 0
            or stream_index in stream_indexes
            or origin_ms < 0
            or duration_ms <= 0
            or sample_count <= 0
            or str(item.get("source") or "") not in supported_sources
            or str(item.get("codec") or "").strip().lower() != "flac"
            or not bool(item.get("equalityVerified"))
            or not re.fullmatch(r"[0-9a-f]{64}", str(item.get("pcmSha256") or ""))
        ):
            return []
        stream_indexes.add(stream_index)
        sources.add(item["source"])
        track_ends.append(origin_ms + duration_ms)
    return track_ends if required_microphone_sources.issubset(sources) else []


def _meeting_retranscription_audio(
    store: MeetingStore, meeting_id: str, assets: Mapping[str, dict[str, Any]]
) -> tuple[str | None, int]:
    """Return the retained mix source and the longest selected provider input."""
    mix = assets.get("playback_mix")
    archive = assets.get("multitrack_flac")
    if mix is None and archive is None:
        return None, 0
    try:
        required_mics = store.required_microphone_sources(meeting_id)
    except OSError, sqlite3.Error:
        return None, 0
    if mix is not None and mix_covers_sources(mix, assets.values(), required_microphone_sources=required_mics):
        try:
            retained_mix_path(_wa().data_dir() / "meetings", meeting_id, mix, verify_hash=False)
        except OSError, ValueError:
            pass
        else:
            return retained_mix_source(mix), int(mix["durationMs"])
    if archive and archive.get("equalityVerified") and _meeting_playback_asset_is_present({"id": meeting_id}, archive):
        return None, max(_lossless_meeting_track_ends(archive, required_mics), default=0)
    return None, 0


async def _meeting_reprocessing_capabilities(
    controller: Any,
    detail: dict[str, Any],
) -> dict[str, Any]:
    """Compute truthful, mode-specific capabilities from durable local evidence."""

    selected_provider = str(_wa().Config.MEETING_FINAL_PROVIDER or "").strip().lower()
    selected_model = _wa().provider_batch_model(selected_provider)
    meeting_id = str(detail.get("id") or "")
    task_registry = getattr(controller, "_meeting_tasks", {})
    active_task = task_registry.get(meeting_id) if isinstance(task_registry, Mapping) and meeting_id else None
    processing_running = bool(
        active_task is not None and callable(getattr(active_task, "done", None)) and not active_task.done()
    )
    try:
        active_task_name = (
            str(active_task.get_name())
            if processing_running and callable(getattr(active_task, "get_name", None))
            else ""
        )
    except Exception:
        active_task_name = ""
    speaker_identity_running = processing_running and active_task_name.startswith("meeting-speaker-refresh-")
    state_reason = (
        (
            "Speaker matches are already being refreshed."
            if speaker_identity_running
            else "This meeting is already being processed."
        )
        if processing_running
        else (
            "Finish the current Meeting processing first."
            if str(detail.get("state") or "") not in {"ready", "analysis_failed"}
            else ""
        )
    )
    assets = {str(item.get("kind") or ""): item for item in detail.get("audioAssets", []) if isinstance(item, dict)}

    mix_source, longest_track_ms = await asyncio.to_thread(
        _meeting_retranscription_audio, controller._meeting_store, meeting_id, assets
    )
    full_reason = state_reason
    if not full_reason and not longest_track_ms:
        full_reason = "No verified recording is available for retranscription."
    if not full_reason and selected_provider not in _wa()._MEETING_FINAL_STT_PROVIDERS:
        full_reason = "Choose a supported final transcription provider in Settings."
    if not full_reason:
        full_reason = _wa()._provider_readiness_error(selected_provider) or ""
    if not full_reason:
        duration_limit = _wa().meeting_max_duration_seconds(
            selected_provider,
            selected_model,
        )
        if duration_limit is not None and longest_track_ms > duration_limit * 1_000:
            full_reason = (
                f"{_wa()._service_label(selected_provider)} accepts recordings up to "
                f"{duration_limit // 60} minutes with the selected model."
            )

    voice_runtime_ready, voice_reason = await _speaker_library_runtime_status(controller)
    available_sources = {
        source
        for source, kind in (
            ("microphone", "playback_microphone"),
            ("system", "playback_system"),
        )
        if _meeting_playback_asset_is_present(detail, assets.get(kind))
    }
    if mix_source is not None and mix_source != "mixed":
        available_sources.add(mix_source)
    has_eligible_speaker_audio = any(
        str(segment.get("revision") or "canonical") == "canonical"
        and str(segment.get("source") or "") in available_sources
        and (str(segment.get("source") or "") == "microphone" or bool(str(segment.get("speakerId") or "").strip()))
        and int(segment.get("endMs") or 0) - int(segment.get("startMs") or 0) >= 2_000
        for segment in detail.get("segments", [])
        if isinstance(segment, dict)
    )
    speaker_reason = state_reason
    if not speaker_reason and not available_sources:
        speaker_reason = (
            "Speaker matching needs a separate microphone or system recording. This meeting has a combined recording."
            if mix_source == "mixed"
            else "Retained speaker playback audio is unavailable."
        )
    if not speaker_reason:
        speaker_reason = voice_reason
    if not speaker_reason and not has_eligible_speaker_audio:
        speaker_reason = "No speech segment is long enough for local speaker matching."

    speaker_available = not speaker_reason
    full_available = not full_reason
    shared_reason = state_reason
    if not shared_reason and not speaker_available and not full_available:
        shared_reason = full_reason or speaker_reason
    return {
        "speakerIdentityAvailable": speaker_available,
        "speakerIdentityUnavailableReason": speaker_reason,
        "fullTranscriptAvailable": full_available,
        "fullTranscriptUnavailableReason": full_reason,
        "unavailableReason": shared_reason,
        "selectedFinalProvider": selected_provider,
        "selectedFinalModel": selected_model,
        "voiceLibraryEnabledForRun": voice_runtime_ready,
        "processingRunning": processing_running,
        "speakerIdentityRunning": speaker_identity_running,
    }


async def _start_meeting_live_preview_best_effort(
    controller: Any,
    meeting: dict[str, Any],
    *,
    timeline_offsets: dict[str, int] | None = None,
) -> tuple[Any | None, bool]:
    """Attach optional provider preview without making it a capture owner."""

    if not _wa()._meeting_live_preview_enabled(meeting):
        return None, False

    try:
        live = await controller.start_meeting_live_transcription(meeting, timeline_offsets=timeline_offsets)
        return live, False
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _wa().logger.warning(
            "Meeting live preview did not start; durable capture continues: {}",
            type(exc).__name__,
        )
        return None, True


async def _adopt_meeting_live_preview(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    live: Any | None,
) -> bool:
    """Publish a preview only while its native-capture generation is owned."""

    async with ownership.setup_lock:
        if not ownership.loss_requested and not ownership.cleanup_complete:
            ownership.live_transcriber = live
            return True

    if live is not None:
        try:
            await _wa()._await_cleanup_barrier(live.stop())
        finally:
            meeting_id = ownership.meeting_id
            if meeting_id and getattr(controller, "_meeting_live_transcribers", {}).get(meeting_id) is live:
                controller._meeting_live_transcribers.pop(meeting_id, None)
    return False


def _meeting_resume_payload(
    meeting_id: str, meeting: dict[str, Any], metadata: dict[str, Any], *, paused: bool = False
) -> dict[str, Any]:
    selection = metadata.get("deviceSelection")
    if not isinstance(selection, dict):
        selection = {}
    payload = {
        "meetingId": meeting_id,
        "aecEnabled": bool(meeting.get("aecEnabled", True)),
        "microphoneNativeEndpointIdHash": str(selection.get("microphoneNativeEndpointIdHash", "")),
        "renderNativeEndpointIdHash": str(selection.get("renderNativeEndpointIdHash", "")),
    }
    if paused:
        payload["captureId"] = metadata.get("captureId")
    return payload


@dataclass(slots=True)
class _MeetingRecorderCallbacks:
    """Bind the preview to one recorder start so a stale callback cannot feed the next preview."""

    controller: Any
    meeting_id: str
    transcriber: Any | None = None

    def on_pcm(self, source: str, pcm: bytes, _header: Any, start_ms: float) -> None:
        self.controller.on_meeting_pcm(self.meeting_id, self.transcriber, source, pcm, start_ms)

    def on_checkpoint(self, checkpoint: dict[str, Any]) -> None:
        self.controller.on_meeting_checkpoint(self.meeting_id, checkpoint)

    async def attach_preview(
        self,
        ownership: _MeetingCaptureOwnership,
        meeting: dict[str, Any],
        *,
        stage: str,
        offset_ms: int | None = None,
    ) -> bool:
        """Return whether the optional preview degraded after local recording started."""
        offsets = None if offset_ms is None else {"microphone": offset_ms, "system": offset_ms}
        live, degraded = await _wa()._start_meeting_live_preview_best_effort(
            self.controller, meeting, timeline_offsets=offsets
        )
        if not await _wa()._adopt_meeting_live_preview(self.controller, ownership, live):
            raise _MeetingCaptureSetupError.admission_lost(f"during {stage} preview setup")
        self.transcriber = live
        return degraded


def _start_meeting_recorder(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    native: dict[str, Any],
    sources: list[dict[str, Any]],
    *,
    operation: Literal["start", "resume", "reconnect"],
    recorder: Any | None = None,
) -> _MeetingRecorderCallbacks:
    """Install cleanup ownership before starting any pipe reader. Caller holds setup_lock."""
    meeting_id = ownership.meeting_id
    callbacks = _MeetingRecorderCallbacks(controller, meeting_id)
    if recorder is None:
        recorder = _wa().MeetingAudioRecorder(
            meeting_id,
            _wa().data_dir() / "meetings",
            controller._meeting_store,
            sample_rate=int(native["sampleRate"]),
            on_pcm=callbacks.on_pcm,
            on_checkpoint=callbacks.on_checkpoint,
        )
    else:
        recorder.on_pcm = callbacks.on_pcm
        recorder.on_checkpoint = callbacks.on_checkpoint
    ownership.recorder = recorder
    try:
        recorder.start(sources)
    except Exception as exc:
        if operation == "reconnect":
            raise
        raise _MeetingCaptureSetupError(
            status=503,
            code=f"frame_recorder_{operation}_failed",
            message=f"Meeting audio persistence could not {operation} ({type(exc).__name__}).",
        ) from exc
    controller._meeting_recorders[meeting_id] = recorder
    return callbacks


def _update_meeting_capture_metadata(
    metadata: dict[str, Any],
    meeting: dict[str, Any],
    native: dict[str, Any],
    *,
    offset_ms: int,
    started_at: str,
    degraded: bool,
    initial: bool = False,
) -> None:
    for key in ("captureId", "sampleRate", "frameDurationMs", "aecActive", "aecRequested"):
        if key in native:
            metadata[key] = native[key]
    metadata.pop("pauseStartedAtMs", None)
    metadata.pop("pauseStartedAtUtc", None)
    metadata["timelineOffsetMs"] = offset_ms
    metadata["timelineStartedAtUtc"] = started_at
    metadata["livePreview"] = _wa()._meeting_live_preview_metadata(
        meeting, degraded=degraded, error_code="live_stt_start_failed" if initial else "live_stt_resume_failed"
    )


async def _commit_meeting_recording(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    claim: AudioAdmissionClaim | None,
    metadata: dict[str, Any],
    *,
    stage: str,
    degraded: bool,
) -> tuple[dict[str, Any], asyncio.CancelledError | None]:
    """Record the transition under the setup lock, then let loss cleanup run before checking durability."""
    async with ownership.setup_lock:
        ownership.check_admission(f"before {stage} committed")
        recording, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(
                controller._meeting_store.transition,
                ownership.meeting_id,
                "recording",
                error_code=metadata["livePreview"]["errorCode"] if degraded else "",
                error_message="Live transcription is unavailable. Durable local audio recording continues."
                if degraded
                else "",
                capture_metadata=metadata,
            )
        )
        ownership.check_admission(f"while {stage} committed")
    if not await _wa()._mark_meeting_capture_durable_if_owned(controller, ownership, claim):
        raise _MeetingCaptureSetupError.admission_lost(f"before {stage} became durable")
    return recording, pending_cancel


async def _publish_meeting_recording(
    controller: Any, meeting_id: str, capture_id: str, recording: dict[str, Any], *, degraded: bool
) -> None:
    controller.start_meeting_capture_watchdog(meeting_id, capture_id)
    await controller.broadcast(meeting_state_event(recording))
    if degraded:
        for source in ("microphone", "system"):
            await controller.broadcast(meeting_live_status_event(meeting_id, source, "degraded", 0))


async def _cleanup_meeting_capture_ownership(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    *,
    error_code: str,
    error_message: str,
) -> dict[str, Any] | None:
    """Release one incomplete capture setup and persist a recoverable state.

    Producer stop is fail-closed and precedes reader join. Claim owners may
    release native-audio admission only after this function returns. A failed
    producer or recorder stop leaves ownership retryable.
    """
    async with ownership.cleanup_lock:
        if ownership.cleanup_complete:
            if not ownership.meeting_id:
                return None
            return await to_thread_cancellation_barrier(
                controller._meeting_store.get,
                ownership.meeting_id,
            )
        meeting_id = ownership.meeting_id
        if not meeting_id:
            ownership.cleanup_complete = True
            return None
        clear_level_state = getattr(
            controller,
            "clear_meeting_audio_level_state",
            None,
        )
        if callable(clear_level_state):
            clear_level_state(meeting_id)

        recorder = ownership.recorder

        try:
            controller.stop_meeting_capture_watchdog(meeting_id)
        except AttributeError:
            # Focused structural controllers may not materialize watchdog
            # storage; there is no task to stop in that case.
            pass
        except Exception:
            _wa().logger.exception("Meeting capture setup watchdog cleanup failed")

        if ownership.native_capture_started:
            prepare_disconnect = getattr(recorder, "prepare_for_expected_disconnect", None)
            if callable(prepare_disconnect):
                prepare_disconnect()
            try:
                native_stop = await to_thread_cancellation_barrier(
                    _wa().call_shell_ipc,
                    "audioMeetingStop",
                    {"meetingId": meeting_id, "captureId": ownership.capture_id},
                    timeout_seconds=4.0,
                )
            except (Exception, asyncio.CancelledError) as exc:
                raise _MeetingCaptureCleanupIncomplete("Meeting native capture stop was not confirmed") from exc
            if not isinstance(native_stop, dict) or native_stop.get("success") is not True:
                raise _MeetingCaptureCleanupIncomplete("Meeting native capture stop was not confirmed")
            ownership.native_capture_started = False

        persistence: dict[str, Any] | None = None
        if recorder is not None:
            try:
                result = await to_thread_cancellation_barrier(recorder.stop, expected_disconnect=True)
            except (Exception, asyncio.CancelledError) as exc:
                _wa().logger.exception("Meeting recorder setup cleanup failed")
                raise _MeetingCaptureCleanupIncomplete("Meeting recorder cleanup did not finish") from exc
            if isinstance(result, dict):
                persistence = result
            if getattr(controller, "_meeting_recorders", {}).get(meeting_id) is recorder:
                controller._meeting_recorders.pop(meeting_id, None)
            ownership.recorder = None

        live = ownership.live_transcriber
        mapped_live = getattr(controller, "_meeting_live_transcribers", {}).get(meeting_id)
        if live is None:
            live = mapped_live
        if live is not None:
            try:
                await live.stop()
                if getattr(controller, "_meeting_live_transcribers", {}).get(meeting_id) is live:
                    controller._meeting_live_transcribers.pop(meeting_id, None)
                ownership.live_transcriber = None
            except Exception, asyncio.CancelledError:
                _wa().logger.exception("Meeting live-transcription setup cleanup failed")

        # Producer shutdown may race one final PCM callback after initial
        # cleanup. Clear throttle state again after producer and readers stop.
        if callable(clear_level_state):
            clear_level_state(meeting_id)

        current = await to_thread_cancellation_barrier(controller._meeting_store.get, meeting_id)
        if current.get("state") in {
            "starting",
            "recording",
            "paused",
            "stopping",
            ownership.failure_state,
        }:
            metadata = dict(current.get("captureMetadata", {}))
            if ownership.capture_id and not metadata.get("captureId"):
                metadata["captureId"] = ownership.capture_id
            if persistence is not None:
                metadata["persistence"] = persistence
            failed = await to_thread_cancellation_barrier(
                controller._meeting_store.transition,
                meeting_id,
                ownership.failure_state,
                error_code=str(error_code)[:120],
                error_message=redact_text(str(error_message))[:240],
                capture_metadata=metadata,
            )
        else:
            failed = current

        if ownership.resume_prewarm:
            controller._resume_idle_mic_prewarm_after_meeting()
            ownership.resume_prewarm = False

        if failed is not None:
            await controller.broadcast(meeting_state_event(failed))
        ownership.cleanup_complete = True
        return failed


async def _cleanup_meeting_capture_ownership_barrier(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    *,
    error_code: str,
    error_message: str,
) -> dict[str, Any] | None:
    return await _wa()._await_cleanup_barrier(
        _cleanup_meeting_capture_ownership(
            controller,
            ownership,
            error_code=error_code,
            error_message=error_message,
        )
    )


async def _cleanup_and_release_meeting_capture_barrier(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    *,
    error_code: str,
    error_message: str,
    claim: AudioAdmissionClaim | None = None,
) -> dict[str, Any] | None:
    """Settle capture resources and the matching lease as one cancellation barrier."""

    async def settle() -> dict[str, Any] | None:
        failed = await _cleanup_meeting_capture_ownership(
            controller,
            ownership,
            error_code=error_code,
            error_message=error_message,
        )
        await _wa()._release_persistent_audio(controller, claim)
        return failed

    return await _wa()._await_cleanup_barrier(settle())


def _meeting_capture_ownership_registry(
    controller: Any,
) -> dict[str, _MeetingCaptureOwnership]:
    registry = getattr(controller, "_meeting_capture_ownerships", None)
    if not isinstance(registry, dict):
        registry = {}
        controller._meeting_capture_ownerships = registry
    return registry


async def _settle_meeting_capture_after_audio_loss(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    *,
    reason: str,
) -> None:
    """Confirm producer stop and persistence before lease owner may release."""

    shutdown = reason == "shutdown"
    ownership.failure_state = "interrupted" if shutdown else "capture_failed"
    error_code = "process_interrupted" if shutdown else "audio_admission_lost"
    error_message = (
        "Scriber stopped while recording; completed audio chunks were preserved."
        if shutdown
        else (
            "Native audio ownership moved to another Scriber controller. "
            "Recording stopped and completed chunks were preserved."
        )
    )
    await _cleanup_meeting_capture_ownership_barrier(
        controller,
        ownership,
        error_code=error_code,
        error_message=error_message,
    )
    if ownership.native_capture_started or ownership.recorder is not None:
        raise _MeetingCaptureCleanupIncomplete("Meeting capture ownership is still active after cleanup")
    if ownership.meeting_id:
        registry = _wa()._meeting_capture_ownership_registry(controller)
        if registry.get(ownership.meeting_id) is ownership:
            registry.pop(ownership.meeting_id, None)


def _meeting_audio_loss_handler(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
) -> AudioAdmissionLossHandler:
    if ownership.meeting_id:
        ownership.identity_settled.set()

    async def handle(_claim: AudioAdmissionClaim, reason: str) -> None:
        ownership.loss_requested = True
        await ownership.identity_settled.wait()
        async with ownership.setup_lock:
            await _settle_meeting_capture_after_audio_loss(
                controller,
                ownership,
                reason=reason,
            )

    return handle


async def _mark_meeting_capture_durable_if_owned(
    controller: Any,
    ownership: _MeetingCaptureOwnership,
    claim: AudioAdmissionClaim | None,
) -> bool:
    """Latch durability without blocking the setup lock needed by loss cleanup."""

    marked = claim is not None and await _wa()._audio_admission_owner(controller).mark_durable(claim)
    async with ownership.setup_lock:
        return bool(marked and not ownership.loss_requested)


def _meeting_active_conflict_error() -> ProviderUserError:
    return ProviderUserError(
        provider="meeting",
        provider_label="Meeting",
        title="Meeting recording active",
        message="Stop the active meeting before starting Live Mic.",
        category=ErrorCategory.CONFIG_INVALID,
        code="meeting_active",
        retryable=False,
    )


async def _live_mic_audio_conflict(
    controller: Any,
    *,
    include_foreign_claim: bool = True,
) -> ProviderUserError | None:
    if bool(getattr(controller, "_voice_enrollment_active", False)):
        return ProviderUserError(
            provider="meeting",
            provider_label="Voice Library",
            title="Voice sample recording active",
            message="Wait for the Voice Library sample to finish before starting Live Mic.",
            category=ErrorCategory.CONFIG_INVALID,
            code="voice_enrollment_active",
            retryable=False,
        )
    if bool(getattr(controller, "_meeting_device_test_active", False)):
        return ProviderUserError(
            provider="meeting",
            provider_label="Meeting",
            title="Meeting device test active",
            message="Wait for the Meeting device test to finish before starting Live Mic.",
            category=ErrorCategory.CONFIG_INVALID,
            code="meeting_device_test_active",
            retryable=False,
        )
    wa = _wa()
    meeting_conflict_fn = wa._active_meeting_audio_conflict
    if not include_foreign_claim:
        if meeting_owns_audio(await meeting_conflict_fn(controller)):
            return _meeting_active_conflict_error()
        return None

    foreign_claim_fn = wa._foreign_persistent_audio_claim
    models = sys.modules.get("src.web_api_models")
    default_meeting_conflict = getattr(models, "_active_meeting_audio_conflict", None)
    default_foreign_claim = getattr(models, "_foreign_persistent_audio_claim", None)
    if meeting_conflict_fn is default_meeting_conflict and foreign_claim_fn is default_foreign_claim:
        owner = wa._audio_admission_owner(controller)
        if (
            isinstance(owner, AudioAdmissionOwner)
            and type(owner).foreign_claim is AudioAdmissionOwner.foreign_claim
            and "foreign_claim" not in owner.__dict__
        ):

            def _read_live_mic_conflicts() -> tuple[dict[str, Any] | None, AudioAdmissionClaim | None]:
                active_meeting = controller._meeting_store.active()
                if meeting_owns_audio(active_meeting):
                    return active_meeting, None
                active_claim = owner.store.active()
                if active_claim is None or active_claim.controller_id == owner.controller_id:
                    return None, None
                return None, active_claim

            active_meeting, foreign = await asyncio.to_thread(_read_live_mic_conflicts)
            if active_meeting is not None:
                return _meeting_active_conflict_error()
            if foreign is None:
                return None
            return wa._live_mic_admission_conflict_info(controller, foreign)

    if not meeting_owns_audio(await meeting_conflict_fn(controller)):
        foreign = await foreign_claim_fn(controller)
        if foreign is None:
            return None
        return wa._live_mic_admission_conflict_info(controller, foreign)
    return _meeting_active_conflict_error()


def _live_mic_admission_conflict_info(
    controller: Any,
    active: AudioAdmissionClaim,
) -> ProviderUserError:
    same_controller = bool(
        active.controller_id and active.controller_id == str(getattr(controller, "_audio_controller_id", "") or "")
    )
    if same_controller:
        return ProviderUserError(
            provider="audio",
            provider_label="Audio capture",
            title="Previous audio cleanup incomplete",
            message=(
                "Scriber could not confirm that the previous native audio capture stopped. "
                + (
                    "Press Stop to retry cleanup before recording again. Restart Scriber if cleanup still fails."
                    if getattr(controller, "_pending_live_mic_native_cleanup", None) is not None
                    else "Restart Scriber before recording again."
                )
            ),
            category=ErrorCategory.CONFIG_INVALID,
            code="recording_cleanup_pending",
            retryable=True,
        )
    return ProviderUserError(
        provider="audio",
        provider_label="Audio capture",
        title="Audio capture active",
        message="Another Scriber controller currently owns native audio capture.",
        category=ErrorCategory.CONFIG_INVALID,
        code="recording_conflict",
        retryable=True,
    )


def _pipeline_native_audio_stop_confirmation(
    pipeline: Any | None,
    *,
    pipeline_stop_completed: bool,
) -> bool | None:
    """Read native ownership independently from downstream finalization."""

    if pipeline is None:
        return True
    confirmation = getattr(pipeline, "native_audio_stop_confirmed", None)
    if not callable(confirmation):
        return True if pipeline_stop_completed else None
    try:
        result = confirmation()
    except Exception as exc:
        _wa().logger.warning(
            "Native-audio stop confirmation read failed: {}",
            type(exc).__name__,
        )
        return None
    return result if result is True or result is False else None


async def _wait_for_voice_enrollment(duration_ms: int) -> None:
    """Clock adapter supplied to the extracted native-capture boundary."""
    await asyncio.sleep(max(0, int(duration_ms)) / 1_000)


class _VoiceCaptureRuntimeAdapter:
    """Exact production adapter for native Voice Library enrollment capture."""

    def is_available(self) -> bool:
        return _wa().shell_ipc_available()

    def call_shell(
        self,
        command: str,
        payload: dict[str, Any],
        *,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        return _wa().call_shell_ipc(command, payload, timeout_seconds=timeout_seconds)

    def create_capture(
        self,
        *,
        sample_rate: int,
        max_duration_seconds: float,
    ) -> VoiceEnrollmentCapturePort:
        return _wa().VoiceEnrollmentCapture(
            sample_rate=sample_rate,
            max_duration_seconds=max_duration_seconds,
        )

    async def wait(self, duration_ms: int) -> None:
        await _wa()._wait_for_voice_enrollment(duration_ms)

    def build_reference_wav(
        self,
        pcm: bytes,
        *,
        sample_rate: int,
    ) -> tuple[bytes, int]:
        return _wa().voice_reference_wav(pcm, sample_rate=sample_rate)
