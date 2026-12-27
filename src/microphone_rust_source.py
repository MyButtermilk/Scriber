"""Rust WASAPI audio sidecar frame source and WAV capture artifact handles."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
import threading
import time
from pathlib import Path
from uuid import UUID

import numpy as np
from loguru import logger

from src.runtime.audio_frame_pipe import (
    AUDIO_FRAME_FLAG_END_OF_STREAM,
    AUDIO_FRAME_FLAG_PREBUFFER,
    AUDIO_FRAME_HEADER_LEN,
    AUDIO_FRAME_VERSION,
    AudioFrameProtocolError,
    AudioFrameSequenceGuard,
    decode_audio_frame_header,
)
from src.runtime.cancellation import to_thread_cancellation_barrier
from src.runtime.shell_ipc import LIVE_MIC_START_TIMEOUT_SECONDS, call_shell_ipc


def _mic():
    return sys.modules["src.microphone"]


class AudioFrameSource:
    """Internal capture boundary for Rust/WASAPI microphone frames."""

    engine = "unknown"
    name = "unknown"

    @property
    def stream(self):
        return None

    @property
    def is_active(self) -> bool:
        return False

    def open(self, callback):
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def stop(self, *, close: bool) -> None:
        raise NotImplementedError

    def native_audio_stop_confirmed(self) -> bool | None:
        """Return whether the native producer is authoritatively stopped.

        ``None`` means the source cannot prove either outcome.  Callers must
        treat both ``None`` and ``False`` as fail-closed ownership states.
        """

        return None

    def diagnostic_snapshot(self) -> dict:
        return {
            "engine": self.engine,
            "frameSource": self.name,
            "hasStream": False,
            "streamActive": False,
        }


def _hash_private_hint(value: str | None) -> str | None:
    if not value:
        return None
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:16]


class RustCaptureWavArtifact:
    """A bounded WAV file leased by Tauri to the Python provider consumer.

    The path is usable only while this object owns the lease. Tauri remains
    cleanup authority, so callers must release the lease after upload rather
    than unlinking the file themselves.
    """

    def __init__(self, payload: dict, *, shell_call=None) -> None:
        if payload.get("schemaVersion") != "1":
            raise ValueError("Rust WAV artifact schema is invalid")
        lease_id = str(payload.get("leaseId") or "").strip().lower()
        try:
            lease_uuid = UUID(lease_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Rust WAV artifact has an invalid lease identifier") from exc
        if lease_uuid.int == 0 or lease_uuid.hex != lease_id:
            raise ValueError("Rust WAV artifact has an invalid lease identifier")
        path = Path(str(payload.get("path") or ""))
        if (
            not path.is_absolute()
            or len(str(path)) > 1_024
            or path.name.casefold() != f"{lease_id}.wav"
            or str(payload.get("format") or "") != "wav_pcm16"
            or str(payload.get("contentType") or "") != "audio/wav"
            or str(payload.get("owner") or "") != "pythonBackendLease"
            or str(payload.get("cleanupCommand") or "") != "audioCaptureArtifactRelease"
        ):
            raise ValueError("Rust WAV artifact contract is invalid")
        self.lease_id = lease_id
        self.path = path
        metadata_fields = (
            "byteLength",
            "pcmBytes",
            "sampleRate",
            "channels",
            "bitsPerSample",
        )
        if any(
            not isinstance(payload.get(field), int) or isinstance(payload.get(field), bool) for field in metadata_fields
        ):
            raise ValueError("Rust WAV artifact metadata types are invalid")
        self.byte_length = payload["byteLength"]
        self.pcm_bytes = payload["pcmBytes"]
        self.sample_rate = payload["sampleRate"]
        self.channels = payload["channels"]
        self.bits_per_sample = payload["bitsPerSample"]
        if (
            self.byte_length != self.pcm_bytes + 44
            or self.pcm_bytes < 0
            or self.byte_length > (64 * 1024 * 1024 + 44)
            or not 8_000 <= self.sample_rate <= 192_000
            or not 1 <= self.channels <= 16
            or self.bits_per_sample != 16
            or self.pcm_bytes % (self.channels * 2) != 0
        ):
            raise ValueError("Rust WAV artifact metadata is invalid")
        self._shell_call = shell_call or call_shell_ipc
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def matches_pcm(self, *, sample_rate: int, channels: int, pcm_bytes: int) -> bool:
        return bool(
            not self._released
            and self.sample_rate == int(sample_rate)
            and self.channels == int(channels)
            and self.pcm_bytes == int(pcm_bytes)
        )

    def open(self):
        if self._released:
            raise RuntimeError("Rust WAV artifact lease was already released")
        handle = self.path.open("rb")
        try:
            if os.fstat(handle.fileno()).st_size != self.byte_length:
                raise RuntimeError("Rust WAV artifact length changed after handoff")
            header = handle.read(44)
            block_align = self.channels * 2
            byte_rate = self.sample_rate * block_align
            if (
                len(header) != 44
                or header[0:4] != b"RIFF"
                or int.from_bytes(header[4:8], "little") != self.pcm_bytes + 36
                or header[8:12] != b"WAVE"
                or header[12:16] != b"fmt "
                or int.from_bytes(header[16:20], "little") != 16
                or int.from_bytes(header[20:22], "little") != 1
                or int.from_bytes(header[22:24], "little") != self.channels
                or int.from_bytes(header[24:28], "little") != self.sample_rate
                or int.from_bytes(header[28:32], "little") != byte_rate
                or int.from_bytes(header[32:34], "little") != block_align
                or int.from_bytes(header[34:36], "little") != self.bits_per_sample
                or header[36:40] != b"data"
                or int.from_bytes(header[40:44], "little") != self.pcm_bytes
            ):
                raise RuntimeError("Rust WAV artifact header is invalid")
            handle.seek(0)
            return handle
        except Exception:
            handle.close()
            raise

    async def open_async(self):
        """Open the lease without abandoning a late file handle on cancel.

        Cancelling ``asyncio.to_thread`` stops only its awaiter.  The worker may
        still open the WAV afterwards, which would leave an unobserved Windows
        handle and make the following shell-owned lease release fail.  Observe
        the bounded open transition, close any late handle, then propagate the
        original cancellation.
        """

        operation = asyncio.create_task(asyncio.to_thread(self.open))
        cancellation: asyncio.CancelledError | None = None
        while not operation.done():
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError as exc:
                cancellation = cancellation or exc
            except BaseException:
                # Observe the worker's exact result below. If cancellation was
                # already requested, it remains authoritative over an open
                # failure that completed afterwards.
                break

        try:
            handle = operation.result()
        except BaseException:
            if cancellation is not None:
                raise cancellation from None
            raise

        if cancellation is not None:
            try:
                handle.close()
            finally:
                raise cancellation
        return handle

    def release(self) -> bool:
        if self._released:
            return True
        try:
            response = self._shell_call(
                "audioCaptureArtifactRelease",
                {"leaseId": self.lease_id},
                timeout_seconds=2.0,
            )
        except Exception:
            return False
        if not isinstance(response, dict) or not bool(response.get("success")):
            return False
        response_payload = response.get("payload")
        if not isinstance(response_payload, dict) or not (
            bool(response_payload.get("released"))
            or response_payload.get("reason") == "audioCaptureArtifactAlreadyReleased"
        ):
            return False
        self._released = True
        return True

    async def release_async(self) -> bool:
        return bool(await to_thread_cancellation_barrier(self.release))

    def diagnostic_snapshot(self) -> dict:
        return {
            "available": not self._released,
            "leaseIdHash": _hash_private_hint(self.lease_id),
            "format": "wav_pcm16",
            "byteLength": self.byte_length,
            "pcmBytes": self.pcm_bytes,
            "sampleRate": self.sample_rate,
            "channels": self.channels,
        }


def _release_invalid_capture_artifact_payload(payload: dict, *, shell_call) -> None:
    """Release a Tauri lease whose remaining Python contract was rejected."""

    lease_id = str(payload.get("leaseId") or "").strip().lower()
    try:
        lease_uuid = UUID(lease_id)
    except ValueError, TypeError, AttributeError:
        return
    if lease_uuid.int == 0 or lease_uuid.hex != lease_id:
        return
    try:
        shell_call(
            "audioCaptureArtifactRelease",
            {"leaseId": lease_id},
            timeout_seconds=2.0,
        )
    except Exception as exc:
        logger.debug("Invalid capture-artifact lease release failed: {}", type(exc).__name__)


def _read_exact(reader, byte_count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = int(byte_count)
    while remaining > 0:
        chunk = reader.read(remaining)
        if not chunk:
            raise EOFError(f"audio frame pipe closed while reading {byte_count} bytes")
        chunks.append(bytes(chunk))
        remaining -= len(chunk)
    return b"".join(chunks)


def _provider_replay_capture_fixture_metadata() -> dict | None:
    """Load synthetic fixture metadata only behind the private replay gate."""

    raw_run_id = str(os.getenv("SCRIBER_B7_PROVIDER_REPLAY_RUN_ID") or "").strip()
    raw_path = str(os.getenv("SCRIBER_RUST_AUDIO_SYNTHETIC_MIC_PCM_S16LE_48000_MONO_PATH") or "").strip()
    if not raw_run_id or not raw_path:
        return None
    try:
        run_id = UUID(raw_run_id)
    except ValueError, TypeError, AttributeError:
        return None
    if run_id.int == 0:
        return None

    fixture_path = Path(raw_path)
    try:
        if not fixture_path.is_absolute() or not fixture_path.is_file():
            return None
        byte_length = int(fixture_path.stat().st_size)
    except OSError:
        return None
    max_fixture_bytes = 48_000 * 1 * 2 * 600
    if byte_length <= 0 or byte_length % 2 != 0 or byte_length > max_fixture_bytes:
        return None

    digest = hashlib.sha256()
    try:
        with fixture_path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return {
        "sha256": digest.hexdigest(),
        "byteLength": byte_length,
        "frameCount": byte_length // 2,
    }


class _RustPrototypeStreamHandle:
    def __init__(self) -> None:
        self.active = False

    def start(self) -> None:
        self.active = True

    def stop(self) -> None:
        self.active = False

    def close(self) -> None:
        self.active = False


class RustPrototypeFrameSource(AudioFrameSource):
    """Reader for the Rust WASAPI capture sidecar.

    Python owns the Pipecat transport queue, but microphone capture itself is
    supplied by the Rust sidecar through private shell IPC and the versioned
    frame pipe.
    """

    engine = "rust-wasapi"
    name = "rust-frame-pipe"

    def __init__(
        self,
        *,
        sample_rate: int,
        target_channels: int,
        block_size: int,
        device,
        shell_call=None,
        reader_factory=None,
        first_frame_timeout_seconds: float | None = None,
        prewarm_id: str = "",
        capture_route: dict | None = None,
        audio_preparation: dict | None = None,
        on_start_marker=None,
        on_provider_replay_fixture_consumed=None,
    ):
        self.sample_rate = int(sample_rate)
        self.target_channels = int(target_channels)
        self.capture_channels = int(target_channels)
        self.block_size = int(block_size)
        self.device = device
        self.fallback_reason = ""
        self.stream_id = ""
        self.native_endpoint_id_hash = None
        self.endpoint_selection = None
        self.sidecar_pid = None
        self.sidecar_exit_status = None
        self.sidecar_uptime_ms = None
        self.sidecar_killed_after_timeout = None
        self.sidecar_wait_error = None
        self.sidecar_connected = None
        self.sidecar_frames_written = None
        self.sidecar_prebuffer_frames_written = None
        self.sidecar_live_frames_written = None
        self.sidecar_bytes_written = None
        self.sidecar_writer_error = None
        self.sidecar_eos_written = None
        self.sidecar_timing_markers: dict[str, int] = {}
        self.sidecar_stop_reason = ""
        self.sidecar_stop_confirmed = None
        self.sidecar_start_count = 0
        # This state is deliberately independent from frame-pipe integrity.
        # A provider/queue failure after an acknowledged sidecar stop must not
        # keep the process-wide native-audio lease forever, while an IPC result
        # whose delivery is unknown must remain fail closed.
        self._native_audio_stop_state: bool | None = True
        self.callback_count = 0
        self.dropped_frame_count = 0
        self.frame_pipe_frames_read = 0
        self.frame_pipe_audio_frames_read = 0
        self.frame_pipe_payload_bytes_read = 0
        self.frame_pipe_total_bytes_read = 0
        self.frame_pipe_sequence_error_count = 0
        self.frame_pipe_protocol_error_count = 0
        self.frame_pipe_last_sequence = None
        self.frame_pipe_last_timestamp_micros = None
        self.frame_pipe_last_flags = None
        self.frame_pipe_prebuffer_frames_read = 0
        self.frame_pipe_prebuffer_audio_frames_read = 0
        self.frame_pipe_live_frames_read = 0
        self.frame_pipe_live_audio_frames_read = 0
        self.frame_pipe_eos_frames_read = 0
        self.frame_pipe_zero_length_eos_frames_read = 0
        self.frame_pipe_prebuffer_after_live_count = 0
        self.frame_pipe_first_live_sequence = None
        self.requested_prebuffer_ms = 0
        self.requested_prewarm_id = str(prewarm_id or "")
        self._opened_with_prewarm_id = ""
        self.capture_route = dict(capture_route) if isinstance(capture_route, dict) else None
        self.audio_preparation = dict(audio_preparation) if isinstance(audio_preparation, dict) else None
        self.capture_route_source = "freshResolution"
        self.device_selection_ms = None
        self.capture_start_response_ms = None
        self.capture_start_queue_ms: float | None = None
        self.capture_start_transport_ms: float | None = None
        self.first_live_frame_wait_ms = None
        self.adopted_prewarm: dict | None = None
        self.frame_pipe_reader_end_reason = "notStarted"
        self.frame_pipe_first_frame_read_ms = None
        self.mid_session_failure_reason = ""
        self.terminal_integrity_error = ""
        self._shell_call = shell_call or call_shell_ipc
        self._reader_factory = reader_factory or open
        self._first_frame_timeout_seconds = (
            _mic()._rust_first_frame_timeout_seconds()
            if first_frame_timeout_seconds is None
            else max(0.05, float(first_frame_timeout_seconds))
        )
        self._stream = _RustPrototypeStreamHandle()
        self._frame_pipe = ""
        self._frame_pipe_hash = None
        self._pending_stop_stream_id = ""
        self._closed = False
        self._callback = None
        self._reader_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._first_frame_event = threading.Event()
        self._live_capture_ready_event = threading.Event()
        self._start_cancelled = threading.Event()
        self._end_of_stream_event = threading.Event()
        self._requires_terminal_eos = False
        self._end_of_stream_wait_seconds = 0.75
        self._external_stop_lock = threading.Lock()
        self._external_stop_state = "idle"
        self._pending_external_stop_error = ""
        self._live_capture_ready = False
        self._sequence_guard = AudioFrameSequenceGuard()
        self._reader_started_at = 0.0
        self._last_callback_at = 0.0
        self._last_error = ""
        self._capture_wav_artifact: RustCaptureWavArtifact | None = None
        self._on_start_marker = on_start_marker
        self._on_provider_replay_fixture_consumed = on_provider_replay_fixture_consumed
        self._provider_replay_capture_fixture = _provider_replay_capture_fixture_metadata()
        self._provider_replay_capture_digest = hashlib.sha256()
        self._provider_replay_fixture_prefix_digest = hashlib.sha256()
        self._provider_replay_fixture_prefix_bytes = 0
        self._provider_replay_tail_bytes = 0
        self._provider_replay_tail_all_zero = True
        self._provider_replay_fixture_consumed_notified = False
        self._provider_replay_exact_end_accepted = False

    def _mark_start(self, marker: str, *, timestamp_ns: int | None = None) -> None:
        callback = self._on_start_marker
        if not callable(callback):
            return
        try:
            callback(marker, timestamp_ns=timestamp_ns)
        except TypeError:
            try:
                callback(marker)
            except Exception:
                return
        except Exception:
            return

    @property
    def stream(self):
        if self._closed:
            return None
        return self._stream

    @property
    def is_active(self) -> bool:
        return bool(self._stream and self._stream.active)

    def prepare_external_stop(self) -> bool:
        """Mark a Tauri-owned replacement handoff before it closes this pipe."""
        with self._external_stop_lock:
            if self._stop_event.is_set() or self._closed:
                return False
            self._external_stop_state = "pending"
            self._pending_external_stop_error = ""
            return True

    def confirm_external_stop(self) -> None:
        """Confirm that a pending pipe close came from a ready replacement."""
        with self._external_stop_lock:
            if self._external_stop_state != "pending":
                return
            self._external_stop_state = "confirmed"
            self._pending_external_stop_error = ""
            if self.frame_pipe_reader_end_reason == "externalHandoffPending":
                self.frame_pipe_reader_end_reason = "externalHandoff"

    def cancel_external_stop(self) -> None:
        """Restore normal failure classification when replacement start fails."""
        report_pipe_closed = False
        pending_error = ""
        with self._external_stop_lock:
            if self._external_stop_state != "pending":
                return
            self._external_stop_state = "idle"
            if self.frame_pipe_reader_end_reason == "externalHandoffPending":
                report_pipe_closed = True
                pending_error = self._pending_external_stop_error
                self.frame_pipe_reader_end_reason = "pipeClosed"
            self._pending_external_stop_error = ""
        if not report_pipe_closed:
            return
        self._last_error = pending_error
        if not self._live_capture_ready and not self.fallback_reason:
            self.fallback_reason = "rustFramePipeClosedBeforeFirstLiveFrame"
        if self._live_capture_ready:
            self.mid_session_failure_reason = "pipeClosed"
            logger.warning(
                "Rust audio frame pipe stopped during a failed external handoff "
                f"after {self.callback_count} frame(s): {pending_error}"
            )

    def _classify_expected_external_close(self, exc: BaseException) -> bool:
        """Classify EOF/OSError closes owned by a prepared Tauri handoff."""

        if not isinstance(exc, (EOFError, OSError)):
            return False

        with self._external_stop_lock:
            if self._external_stop_state not in {"pending", "confirmed"}:
                return False
            if self._external_stop_state == "pending":
                self._pending_external_stop_error = str(exc)
                self.frame_pipe_reader_end_reason = "externalHandoffPending"
            else:
                self.frame_pipe_reader_end_reason = "externalHandoff"
            return True

    def open(self, callback):
        self._callback = callback
        if self._capture_wav_artifact is not None:
            self._capture_wav_artifact.release()
            self._capture_wav_artifact = None
        if self._pending_stop_stream_id and self._request_sidecar_stop(
            self._pending_stop_stream_id,
            timeout_seconds=2.0,
        ):
            self._pending_stop_stream_id = ""
        selection_started = time.monotonic()
        provider_replay_capture = self._provider_replay_capture_fixture is not None
        if not provider_replay_capture and self.requested_prewarm_id and isinstance(self.capture_route, dict):
            # The route belongs to the exact leased prewarm ID. Rust remains
            # authoritative: it opens the requested/default endpoint and
            # compares that actual endpoint with the one prewarm opened before
            # exposing any buffered audio.
            selection = {
                "devicePreference": str(self.capture_route.get("devicePreference") or self.device or "default"),
                "portAudioLabel": str(self.capture_route.get("portAudioLabel") or ""),
                "nativeEndpointIdHash": (str(self.capture_route.get("nativeEndpointIdHash") or "") or None),
            }
            self.capture_route_source = "prewarmLease"
        else:
            selection = _mic()._rust_audio_device_selection_payload(
                self.device,
                sample_rate=self.sample_rate,
                channels=self.target_channels,
                shell_call=self._shell_call,
            )
            self.capture_route_source = "freshResolution"
        self.device_selection_ms = round(
            max(0.0, time.monotonic() - selection_started) * 1000.0,
            3,
        )
        self._mark_start("capture_route_ready")
        # Only an adopted stream has history. On a fresh stream the worker
        # would tag newly captured audio as prebuffer, delaying readiness by
        # the entire configured window. Replay also starts at byte zero.
        prewarm_id = "" if provider_replay_capture else self.requested_prewarm_id
        # The shell accepts each prewarm ID once. A watchdog restart after a lost
        # device must open a fresh stream, or no restart could ever succeed.
        self._opened_with_prewarm_id = prewarm_id
        self.requested_prewarm_id = ""
        self.capture_route = None
        self.requested_prebuffer_ms = _mic()._rust_audio_prebuffer_ms() if prewarm_id else 0
        payload = {
            "sampleRate": self.sample_rate,
            "channels": self.target_channels,
            "blockSize": self.block_size,
            "devicePreference": selection.get("devicePreference") or str(self.device or "default"),
            "portAudioLabel": selection.get("portAudioLabel") or "",
            "nativeEndpointIdHash": selection.get("nativeEndpointIdHash") or None,
            "prebufferMs": self.requested_prebuffer_ms,
            "prewarmId": prewarm_id,
            "frameProtocol": {
                "magic": "SAF1",
                "version": AUDIO_FRAME_VERSION,
                "headerBytes": AUDIO_FRAME_HEADER_LEN,
                "sampleFormat": "pcm_i16_le",
                "zeroLengthEndOfStream": True,
            },
        }
        if self._provider_replay_capture_fixture is not None:
            # This private, process-bound benchmark mode makes the synthetic
            # source write exactly one fixture (including only the final block
            # padding) and then EOS. Normal synthetic and WASAPI capture keep
            # their existing open-ended lifecycle.
            payload["providerReplayFixtureExactEnd"] = True
        if self.audio_preparation is not None:
            payload["audioPreparation"] = dict(self.audio_preparation)
        self._provider_replay_exact_end_accepted = False
        self._mark_start("audio_capture_start_ipc_started")
        capture_start_started = time.monotonic()
        self._native_audio_stop_state = None
        response = self._shell_call("audioCaptureStart", payload, timeout_seconds=LIVE_MIC_START_TIMEOUT_SECONDS)
        self.capture_start_response_ms = round(
            max(0.0, time.monotonic() - capture_start_started) * 1000.0,
            3,
        )
        self._mark_start("audio_capture_start_ipc_done")
        if not isinstance(response, dict):
            self.fallback_reason = "rustCaptureInvalidResponse"
            raise RuntimeError("Rust audio capture start returned an invalid response")
        timings = response.get("clientTimingsMs")
        self.capture_start_queue_ms = timings.get("queue") if isinstance(timings, dict) else None
        self.capture_start_transport_ms = timings.get("transport") if isinstance(timings, dict) else None
        response_payload = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(response_payload, dict):
            response_payload = {}
        if not bool(response.get("success")):
            # The Tauri sidecar client stops and reaps every partially started
            # process before returning an explicit failed start response.
            self._native_audio_stop_state = True
            error_code = str(response.get("errorCode") or "audioCaptureStartFailed")
            fallback_reason = str(response.get("fallbackReason") or error_code)
            self.fallback_reason = error_code
            raise RuntimeError(f"Rust audio capture start failed: {fallback_reason}")
        self._last_error = ""
        self.terminal_integrity_error = ""
        self.sidecar_timing_markers = {}
        self.sidecar_eos_written = None
        self._requires_terminal_eos = False
        # A successful Rust start is serialized with, and drains, any capture
        # left registered by an earlier timed-out stop.
        self._pending_stop_stream_id = ""
        self.sidecar_stop_confirmed = None
        self.wasapi_client_reused = bool(response_payload.get("wasapiClientReused"))
        self.demoted_prewarm_id = ""
        self.demoted_prewarm_payload: dict | None = None
        self.stream_id = str(response_payload.get("streamId") or "")
        self._frame_pipe = str(response_payload.get("framePipe") or "")
        self._frame_pipe_hash = _hash_private_hint(self._frame_pipe)
        self.native_endpoint_id_hash = response_payload.get("nativeEndpointIdHash")
        endpoint_selection = response_payload.get("endpointSelection")
        self.endpoint_selection = endpoint_selection if isinstance(endpoint_selection, dict) else None
        adopted_prewarm = response_payload.get("adoptedPrewarm")
        self.adopted_prewarm = adopted_prewarm if isinstance(adopted_prewarm, dict) else None
        self.sidecar_pid = response_payload.get("sidecarPid")
        if self.stream_id:
            self.sidecar_start_count += 1
        try:
            if not self.stream_id:
                self.fallback_reason = "rustStreamIdMissing"
                raise RuntimeError("Rust audio capture did not return a stream ID")
            if self._provider_replay_capture_fixture is not None:
                if response_payload.get("providerReplayFixtureExactEndAccepted") is not True:
                    self.fallback_reason = "rustProviderReplayFixtureExactEndRejected"
                    raise RuntimeError("Rust audio capture did not accept the exact provider replay fixture boundary")
                self._provider_replay_exact_end_accepted = True
            self.capture_channels = max(
                1,
                int(response_payload.get("captureChannels") or self.target_channels),
            )
            self.target_channels = max(
                1,
                int(response_payload.get("channels") or self.target_channels),
            )
            returned_rate = int(response_payload.get("sampleRate") or self.sample_rate)
            sample_format = str(response_payload.get("sampleFormat") or "pcm_i16_le")
            if returned_rate != self.sample_rate:
                self.fallback_reason = "rustSampleRateMismatch"
                raise RuntimeError(
                    f"Rust audio capture returned sample rate {returned_rate}, expected {self.sample_rate}"
                )
            if sample_format != "pcm_i16_le":
                self.fallback_reason = "rustSampleFormatMismatch"
                raise RuntimeError(f"Rust audio capture returned unsupported sample format {sample_format}")
            authoritative_frame_protocol = response_payload.get("audioFrameProtocol")
            if not isinstance(authoritative_frame_protocol, dict):
                authoritative_frame_protocol = response_payload.get("frameProtocol")
            if isinstance(authoritative_frame_protocol, dict):
                returned_magic = str(authoritative_frame_protocol.get("magic") or "")
                returned_version = int(authoritative_frame_protocol.get("version") or 0)
                returned_header_bytes = int(authoritative_frame_protocol.get("headerBytes") or 0)
                returned_sample_format = str(authoritative_frame_protocol.get("sampleFormat") or "")
                returned_zero_length_eos = bool(authoritative_frame_protocol.get("zeroLengthEndOfStream"))
                if (
                    returned_magic != "SAF1"
                    or returned_version != AUDIO_FRAME_VERSION
                    or returned_header_bytes != AUDIO_FRAME_HEADER_LEN
                    or returned_sample_format != "pcm_i16_le"
                    or not returned_zero_length_eos
                ):
                    self.fallback_reason = "rustFrameProtocolMismatch"
                    raise RuntimeError("Rust audio capture returned an incompatible frame protocol")
                self._requires_terminal_eos = True
            if not self._frame_pipe:
                self.fallback_reason = "rustFramePipeMissing"
                raise RuntimeError("Rust audio capture did not return a frame pipe")
        except Exception:
            if self.stream_id and self._request_sidecar_stop(self.stream_id, timeout_seconds=0.75):
                self._clear_capture_identity()
            raise
        return self

    def cancel_pending_start(self) -> None:
        """Wake only the first-live wait. The stop owner still drains native EOS."""
        self._start_cancelled.set()
        self._live_capture_ready_event.set()

    def start(self) -> None:
        if self._reader_thread and self._reader_thread.is_alive():
            return
        if not self._frame_pipe:
            if self._closed:
                raise RuntimeError("Rust audio frame source is closed")
            if not callable(self._callback):
                raise RuntimeError("Rust audio frame source callback is not configured")
            self.open(self._callback)
        self._stop_event.clear()
        with self._external_stop_lock:
            self._external_stop_state = "idle"
            self._pending_external_stop_error = ""
        self._first_frame_event.clear()
        self._live_capture_ready_event.clear()
        self._end_of_stream_event.clear()
        self._live_capture_ready = False
        self._sequence_guard = AudioFrameSequenceGuard()
        self._reset_provider_replay_capture_tracking()
        self._reader_started_at = time.monotonic()
        self.frame_pipe_reader_end_reason = "running"
        self.frame_pipe_first_frame_read_ms = None
        self._stream.start()
        self._reader_thread = threading.Thread(
            target=self._read_frame_pipe,
            name="scriber-rust-audio-frame-pipe",
            daemon=True,
        )
        self._reader_thread.start()
        # Adopted PREBUFFER frames intentionally arrive before the replacement
        # WASAPI IAudioClient has started. They are durable audio and must still
        # reach the callback, but they are not proof that the new live capture
        # owns the endpoint. Only the first non-PREBUFFER frame may release the
        # caller to commit prewarm adoption and publish on_ready.
        first_live_started = time.monotonic()
        # Stop may arrive during open(), before we clear the readiness event.
        live_ready = self._start_cancelled.is_set() or self._live_capture_ready_event.wait(
            self._first_frame_timeout_seconds
        )
        self.first_live_frame_wait_ms = round(
            max(0.0, time.monotonic() - first_live_started) * 1000.0,
            3,
        )
        if self._start_cancelled.is_set():
            return
        if not live_ready:
            self.fallback_reason = "rustFirstLiveFrameTimeout"
            self.stop(close=True)
            raise RuntimeError("Rust audio capture did not deliver a first live frame in time")
        if not self._live_capture_ready:
            error = self._last_error or "frame pipe ended before the first live frame"
            self.stop(close=True)
            raise RuntimeError(f"Rust audio capture failed before first frame became live-ready: {error}")
        self._mark_start("first_live_frame_ready")

    def stop(self, *, close: bool, demote_to_prewarm: bool = False) -> None:
        stop_stream_id = self.stream_id or self._pending_stop_stream_id
        stop_confirmed = not bool(stop_stream_id)
        terminal_integrity_error = ""
        if stop_stream_id:
            stop_confirmed = self._request_sidecar_stop(
                stop_stream_id,
                timeout_seconds=0.75,
                demote_to_prewarm=demote_to_prewarm,
            )
        if stop_stream_id and not stop_confirmed:
            # A short response timeout can occur while another command owns the
            # audio IPC lane. Once the reader is quiescent, make one longer
            # bounded reconciliation attempt before retaining deferred owner
            # identity for a future open/start transition.
            stop_confirmed = self._request_sidecar_stop(
                stop_stream_id,
                timeout_seconds=2.0,
                demote_to_prewarm=False,
            )
        if stop_stream_id and not stop_confirmed and self._requires_terminal_eos:
            terminal_integrity_error = "rustAudioCaptureStopUnconfirmed"
        elif stop_confirmed and stop_stream_id:
            if self.sidecar_writer_error:
                terminal_integrity_error = "rustAudioSidecarWriterFailed"
            elif self.sidecar_eos_written is False:
                terminal_integrity_error = "rustSidecarDidNotWriteEndOfStream"
            elif self._requires_terminal_eos:
                # A timed-out first request can reconcile as noActiveCapture
                # after Tauri has consumed the authoritative stop result. For
                # protocol v2, the independently observed EOS is the durable
                # proof; a success response without it is not completion.
                if not self._end_of_stream_event.wait(timeout=self._end_of_stream_wait_seconds):
                    terminal_integrity_error = "rustFramePipeMissingEndOfStream"
            elif self.sidecar_eos_written is True and not self._end_of_stream_event.wait(
                timeout=self._end_of_stream_wait_seconds
            ):
                terminal_integrity_error = "rustFramePipeMissingEndOfStream"
        if terminal_integrity_error:
            self.terminal_integrity_error = terminal_integrity_error
            self._last_error = terminal_integrity_error
            self.mid_session_failure_reason = "captureIntegrityFailure"
        self._stop_event.set()
        if self._reader_thread and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=0.5)
        self._stream.stop()
        if stop_confirmed:
            self._pending_stop_stream_id = ""
        elif stop_stream_id:
            self._pending_stop_stream_id = stop_stream_id
        self._clear_capture_identity()
        if close:
            self._stream.close()
            self._closed = True
        if terminal_integrity_error:
            raise RuntimeError(terminal_integrity_error)

    def _request_sidecar_stop(
        self,
        stream_id: str,
        *,
        timeout_seconds: float,
        demote_to_prewarm: bool = False,
    ) -> bool:
        stop_payload: dict[str, object] = {"streamId": stream_id}
        if demote_to_prewarm:
            stop_payload["demoteToPrewarm"] = True
        try:
            response = self._shell_call(
                "audioCaptureStop",
                stop_payload,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            self._last_error = str(exc)
            self.sidecar_stop_confirmed = False
            self._native_audio_stop_state = False
            return False
        if not isinstance(response, dict) or not bool(response.get("success")):
            if isinstance(response, dict):
                self._last_error = str(
                    response.get("fallbackReason") or response.get("errorCode") or "audioCaptureStopFailed"
                )
            else:
                self._last_error = "audioCaptureStopInvalidResponse"
            self.sidecar_stop_confirmed = False
            self._native_audio_stop_state = False
            return False
        response_payload = response.get("payload")
        if not isinstance(response_payload, dict):
            self._last_error = "audioCaptureStopInvalidPayload"
            self.sidecar_stop_confirmed = False
            self._native_audio_stop_state = False
            return False
        self._record_sidecar_stop(response_payload)
        self.sidecar_stop_confirmed = True
        self._native_audio_stop_state = True
        return True

    def _clear_capture_identity(self) -> None:
        self.stream_id = ""
        self._frame_pipe = ""
        self._frame_pipe_hash = None
        self.sidecar_pid = None

    def _record_sidecar_stop(self, payload: dict) -> None:
        self.sidecar_exit_status = payload.get("exitStatus")
        self.sidecar_uptime_ms = payload.get("sidecarUptimeMs")
        self.sidecar_killed_after_timeout = payload.get("sidecarKilledAfterTimeout")
        self.sidecar_wait_error = payload.get("sidecarWaitError")
        self.sidecar_connected = payload.get("connected")
        self.sidecar_frames_written = payload.get("framesWritten")
        self.sidecar_prebuffer_frames_written = payload.get("prebufferFramesWritten")
        self.sidecar_live_frames_written = payload.get("liveFramesWritten")
        self.sidecar_bytes_written = payload.get("bytesWritten")
        self.sidecar_writer_error = payload.get("writerError")
        eos_written = payload.get("eosWritten")
        if isinstance(eos_written, bool):
            self.sidecar_eos_written = eos_written
        self.sidecar_stop_reason = str(payload.get("reason") or "")
        if payload.get("demotedToPrewarm") is True:
            demoted_id = str(payload.get("prewarmId") or "").strip()
            if demoted_id:
                self.demoted_prewarm_id = demoted_id
                self.demoted_prewarm_payload = dict(payload)
        artifact_payload = payload.get("captureArtifact")
        if isinstance(artifact_payload, dict):
            try:
                artifact = RustCaptureWavArtifact(
                    artifact_payload,
                    shell_call=self._shell_call,
                )
                current_artifact = self._capture_wav_artifact
                if current_artifact is None or current_artifact.lease_id != artifact.lease_id:
                    if current_artifact is not None:
                        current_artifact.release()
                    self._capture_wav_artifact = artifact
            except (OSError, TypeError, ValueError) as exc:
                self._last_error = f"rustCaptureArtifactInvalid:{type(exc).__name__}"
                _release_invalid_capture_artifact_payload(
                    artifact_payload,
                    shell_call=self._shell_call,
                )
        timing_markers = payload.get("timingMarkers")
        if isinstance(timing_markers, dict):
            for marker in (
                "last_audio_frame_captured",
                "capture_stopped",
                "encoder_tail_started",
                "encoder_tail_completed",
            ):
                timestamp_ns = timing_markers.get(marker)
                if isinstance(timestamp_ns, int) and not isinstance(timestamp_ns, bool) and timestamp_ns > 0:
                    self.sidecar_timing_markers[marker] = timestamp_ns
                    self._mark_start(marker, timestamp_ns=timestamp_ns)
        if self.sidecar_writer_error:
            self._last_error = str(self.sidecar_writer_error)

    def native_audio_stop_confirmed(self) -> bool | None:
        """Expose only authoritative native-process ownership state."""

        if self.stream_id or self._pending_stop_stream_id:
            return False
        return self._native_audio_stop_state

    def diagnostic_snapshot(self) -> dict:
        with self._external_stop_lock:
            external_stop_state = self._external_stop_state
        return {
            "engine": self.engine,
            "frameSource": self.name,
            "hasStream": bool(self._frame_pipe_hash or self.stream_id),
            "streamActive": self.is_active,
            "sampleRate": self.sample_rate,
            "targetChannels": self.target_channels,
            "captureChannels": self.capture_channels,
            "blockSize": self.block_size,
            "device": str(self.device),
            "requestedPrebufferMs": self.requested_prebuffer_ms,
            "requestedPrewarmIdHash": _hash_private_hint(self.requested_prewarm_id or self._opened_with_prewarm_id),
            "captureRouteSource": self.capture_route_source,
            "deviceSelectionMs": self.device_selection_ms,
            "captureStartResponseMs": self.capture_start_response_ms,
            "captureStartQueueMs": self.capture_start_queue_ms,
            "captureStartTransportMs": self.capture_start_transport_ms,
            "captureStartTimeoutMs": LIVE_MIC_START_TIMEOUT_SECONDS * 1000.0,
            "firstLiveFrameWaitMs": self.first_live_frame_wait_ms,
            "adoptedPrewarm": self._redacted_adopted_prewarm(),
            "streamIdHash": _hash_private_hint(self.stream_id),
            "pendingStopStreamIdHash": _hash_private_hint(self._pending_stop_stream_id),
            "sidecarStopConfirmed": self.sidecar_stop_confirmed,
            "framePipeHash": self._frame_pipe_hash,
            "nativeEndpointIdHash": self.native_endpoint_id_hash,
            "endpointSelection": self.endpoint_selection,
            "sidecarPid": self.sidecar_pid,
            "sidecarExitStatus": self.sidecar_exit_status,
            "sidecarUptimeMs": self.sidecar_uptime_ms,
            "sidecarKilledAfterTimeout": self.sidecar_killed_after_timeout,
            "sidecarWaitError": self.sidecar_wait_error,
            "sidecarConnected": self.sidecar_connected,
            "sidecarFramesWritten": self.sidecar_frames_written,
            "sidecarPrebufferFramesWritten": self.sidecar_prebuffer_frames_written,
            "sidecarLiveFramesWritten": self.sidecar_live_frames_written,
            "sidecarBytesWritten": self.sidecar_bytes_written,
            "sidecarWriterError": self.sidecar_writer_error,
            "sidecarEosWritten": self.sidecar_eos_written,
            "sidecarTimingMarkers": dict(self.sidecar_timing_markers),
            "sidecarStopReason": self.sidecar_stop_reason,
            "captureWavArtifact": (
                self._capture_wav_artifact.diagnostic_snapshot() if self._capture_wav_artifact is not None else None
            ),
            "sidecarStartCount": self.sidecar_start_count,
            "sidecarRestartCount": max(0, int(self.sidecar_start_count) - 1),
            "readerThreadAlive": bool(self._reader_thread and self._reader_thread.is_alive()),
            "callbackCount": self.callback_count,
            "droppedFrameCount": self.dropped_frame_count,
            "framePipeFramesRead": self.frame_pipe_frames_read,
            "framePipeAudioFramesRead": self.frame_pipe_audio_frames_read,
            "framePipePayloadBytesRead": self.frame_pipe_payload_bytes_read,
            "framePipeTotalBytesRead": self.frame_pipe_total_bytes_read,
            "framePipeSequenceErrorCount": self.frame_pipe_sequence_error_count,
            "framePipeProtocolErrorCount": self.frame_pipe_protocol_error_count,
            "framePipeLastSequence": self.frame_pipe_last_sequence,
            "framePipeLastTimestampMicros": self.frame_pipe_last_timestamp_micros,
            "framePipeLastFlags": self.frame_pipe_last_flags,
            "framePipePrebufferFramesRead": self.frame_pipe_prebuffer_frames_read,
            "framePipePrebufferAudioFramesRead": self.frame_pipe_prebuffer_audio_frames_read,
            "framePipeLiveFramesRead": self.frame_pipe_live_frames_read,
            "framePipeLiveAudioFramesRead": self.frame_pipe_live_audio_frames_read,
            "framePipeEosFramesRead": self.frame_pipe_eos_frames_read,
            "terminalEosRequired": bool(self._requires_terminal_eos),
            "framePipePrebufferAfterLiveCount": self.frame_pipe_prebuffer_after_live_count,
            "framePipeFirstLiveSequence": self.frame_pipe_first_live_sequence,
            "liveCaptureReady": self._live_capture_ready,
            "framePipeReaderEndReason": self.frame_pipe_reader_end_reason,
            "externalStopState": external_stop_state,
            "framePipeFirstFrameReadMs": self.frame_pipe_first_frame_read_ms,
            "midSessionFailureReason": self.mid_session_failure_reason,
            "terminalIntegrityError": self.terminal_integrity_error,
            "fallbackReason": self.fallback_reason,
            "lastError": self._last_error,
            "lastCallbackAgoSeconds": (
                round(time.monotonic() - self._last_callback_at, 3) if self._last_callback_at > 0 else None
            ),
        }

    def take_capture_wav_artifact(self) -> RustCaptureWavArtifact | None:
        artifact, self._capture_wav_artifact = self._capture_wav_artifact, None
        return artifact

    def _reset_provider_replay_capture_tracking(self) -> None:
        if self._provider_replay_capture_fixture is None:
            return
        self._provider_replay_capture_digest = hashlib.sha256()
        self._provider_replay_fixture_prefix_digest = hashlib.sha256()
        self._provider_replay_fixture_prefix_bytes = 0
        self._provider_replay_tail_bytes = 0
        self._provider_replay_tail_all_zero = True
        self._provider_replay_fixture_consumed_notified = False

    def _track_provider_replay_capture_payload(self, payload: bytes) -> bool:
        fixture = self._provider_replay_capture_fixture
        if fixture is None or not payload:
            return False

        self._provider_replay_capture_digest.update(payload)
        fixture_bytes = int(fixture["byteLength"])
        prefix_remaining = max(
            0,
            fixture_bytes - self._provider_replay_fixture_prefix_bytes,
        )
        prefix_size = min(prefix_remaining, len(payload))
        if prefix_size:
            prefix = payload[:prefix_size]
            self._provider_replay_fixture_prefix_digest.update(prefix)
            self._provider_replay_fixture_prefix_bytes += prefix_size

        tail = payload[prefix_size:]
        if tail:
            self._provider_replay_tail_bytes += len(tail)
            if any(tail):
                self._provider_replay_tail_all_zero = False

        if (
            self._provider_replay_fixture_prefix_bytes >= fixture_bytes
            and not self._provider_replay_fixture_consumed_notified
        ):
            self._provider_replay_fixture_consumed_notified = True
            return True
        return False

    def _notify_provider_replay_fixture_consumed(self) -> None:
        callback = self._on_provider_replay_fixture_consumed
        if callable(callback):
            try:
                callback()
            except Exception as exc:
                # This is a benchmark-only timing hint. The attestation remains
                # authoritative and fails closed if capture runs too long.
                logger.debug("Provider-replay fixture callback failed: {}", type(exc).__name__)

    def provider_replay_capture_attestation(self) -> dict | None:
        """Return benchmark-only proof for PCM read from the Rust frame pipe.

        The fixture gate is deliberately evaluated before any hashing. Normal
        microphone sessions therefore never compute or expose audio digests.
        Run/sample/session/process binding is added later by the private
        provider-replay registry rather than trusted from this reader.
        """

        fixture = self._provider_replay_capture_fixture
        if fixture is None:
            return None
        bytes_per_frame = max(1, int(self.capture_channels) * 2)
        prefix_bytes = int(self._provider_replay_fixture_prefix_bytes)
        tail_bytes = int(self._provider_replay_tail_bytes)
        prefix_matches = bool(
            prefix_bytes == int(fixture["byteLength"])
            and self._provider_replay_fixture_prefix_digest.hexdigest() == fixture["sha256"]
        )
        tail_aligned = tail_bytes % bytes_per_frame == 0
        trailing_frames = tail_bytes // bytes_per_frame
        expected_trailing_frames = (-int(fixture["frameCount"])) % int(self.block_size)
        tail_valid = bool(
            prefix_matches
            and tail_aligned
            and self._provider_replay_tail_all_zero
            and self._provider_replay_exact_end_accepted
            and trailing_frames == expected_trailing_frames
        )
        return {
            "contractVersion": 1,
            "source": "rust_audio_frame_pipe_reader",
            "fixturePcmSha256": fixture["sha256"],
            "capturedPcmSha256": self._provider_replay_capture_digest.hexdigest(),
            "sampleRate": int(self.sample_rate),
            "channels": int(self.capture_channels),
            "sampleWidthBytes": 2,
            "fixturePayloadBytesRead": prefix_bytes,
            "fixtureAudioFramesRead": prefix_bytes // 2,
            "payloadBytesRead": int(self.frame_pipe_payload_bytes_read),
            "audioFramesRead": int(self.frame_pipe_audio_frames_read),
            "trailingZeroFrames": trailing_frames,
            "expectedTrailingZeroFrames": expected_trailing_frames,
            "captureBlockSizeFrames": int(self.block_size),
            "exactFixtureEndAccepted": bool(self._provider_replay_exact_end_accepted),
            "eosFramesRead": int(self.frame_pipe_eos_frames_read),
            "eosObserved": bool(
                self.frame_pipe_eos_frames_read == 1
                and self.frame_pipe_zero_length_eos_frames_read == 1
                and self.frame_pipe_reader_end_reason == "endOfStream"
            ),
            "sidecarEosWritten": self.sidecar_eos_written,
            "droppedFrameCount": int(self.dropped_frame_count),
            "sequenceErrorCount": int(self.frame_pipe_sequence_error_count),
            "protocolErrorCount": int(self.frame_pipe_protocol_error_count),
            "prebufferAfterLiveCount": int(self.frame_pipe_prebuffer_after_live_count),
            "readerEndReason": self.frame_pipe_reader_end_reason,
            "tailKind": "zero_pcm_s16le" if tail_valid else "invalid",
            "fixturePrefixMatched": prefix_matches,
            "tailAllZero": bool(self._provider_replay_tail_all_zero),
        }

    def _redacted_adopted_prewarm(self) -> dict | None:
        if not isinstance(self.adopted_prewarm, dict):
            return None
        payload = dict(self.adopted_prewarm)
        if "prewarmId" in payload:
            payload["prewarmIdHash"] = _hash_private_hint(str(payload.pop("prewarmId") or ""))
        stop_payload = payload.get("stop")
        if isinstance(stop_payload, dict) and "prewarmId" in stop_payload:
            stop_payload = dict(stop_payload)
            stop_payload["prewarmIdHash"] = _hash_private_hint(str(stop_payload.pop("prewarmId") or ""))
            payload["stop"] = stop_payload
        return payload

    def _read_frame_pipe(self) -> None:
        try:
            with self._reader_factory(self._frame_pipe, "rb", buffering=0) as reader:
                while not self._stop_event.is_set():
                    header_bytes = _read_exact(reader, AUDIO_FRAME_HEADER_LEN)
                    self.frame_pipe_total_bytes_read += len(header_bytes)
                    header = decode_audio_frame_header(header_bytes)
                    payload = _read_exact(reader, header.payload_len)
                    self.frame_pipe_payload_bytes_read += len(payload)
                    self.frame_pipe_total_bytes_read += len(payload)
                    self._sequence_guard.verify_and_advance(header)
                    if int(header.channels) != int(self.capture_channels):
                        raise AudioFrameProtocolError(
                            f"Rust audio frame channel mismatch: expected {self.capture_channels}, got {header.channels}"
                        )
                    is_prebuffer = bool(header.flags & AUDIO_FRAME_FLAG_PREBUFFER)
                    is_end_of_stream = bool(header.flags & AUDIO_FRAME_FLAG_END_OF_STREAM)
                    if is_prebuffer and self.frame_pipe_live_frames_read > 0:
                        self.frame_pipe_prebuffer_after_live_count += 1
                        raise AudioFrameProtocolError("Rust audio prebuffer frame arrived after live frame")
                    self.frame_pipe_frames_read += 1
                    self.frame_pipe_audio_frames_read += int(header.frame_count)
                    self.frame_pipe_last_sequence = int(header.sequence)
                    self.frame_pipe_last_timestamp_micros = int(header.timestamp_micros)
                    self.frame_pipe_last_flags = int(header.flags)
                    if is_end_of_stream:
                        self.frame_pipe_eos_frames_read += 1
                    if is_end_of_stream and int(header.frame_count) == 0:
                        if int(header.payload_len) == 0:
                            self.frame_pipe_zero_length_eos_frames_read += 1
                        self.frame_pipe_reader_end_reason = "endOfStream"
                        self._end_of_stream_event.set()
                        self._live_capture_ready_event.set()
                        break
                    fixture_consumed_now = self._track_provider_replay_capture_payload(payload)
                    if is_prebuffer:
                        self.frame_pipe_prebuffer_frames_read += 1
                        self.frame_pipe_prebuffer_audio_frames_read += int(header.frame_count)
                    else:
                        self.frame_pipe_live_frames_read += 1
                        self.frame_pipe_live_audio_frames_read += int(header.frame_count)
                        if self.frame_pipe_first_live_sequence is None:
                            self.frame_pipe_first_live_sequence = int(header.sequence)
                    if self.frame_pipe_first_frame_read_ms is None and self._reader_started_at > 0:
                        self.frame_pipe_first_frame_read_ms = round(
                            (time.monotonic() - self._reader_started_at) * 1000.0,
                            3,
                        )
                    samples = np.frombuffer(payload, dtype="<i2")
                    audio = samples.reshape((header.frame_count, header.channels))
                    callback = self._callback
                    callback_succeeded = False
                    if callable(callback):
                        try:
                            callback(
                                audio,
                                header.frame_count,
                                {
                                    "timestamp_micros": header.timestamp_micros,
                                    "engine": self.engine,
                                },
                                None,
                            )
                            callback_succeeded = True
                        except Exception:
                            self.dropped_frame_count += 1
                            raise
                    else:
                        self.dropped_frame_count += 1
                    self.callback_count += 1
                    self._last_callback_at = time.monotonic()
                    self._first_frame_event.set()
                    if not is_prebuffer and callback_succeeded:
                        self._live_capture_ready = True
                        self._live_capture_ready_event.set()
                    if fixture_consumed_now:
                        self._notify_provider_replay_fixture_consumed()
                    if is_end_of_stream:
                        self.frame_pipe_reader_end_reason = "endOfStream"
                        self._end_of_stream_event.set()
                        self._live_capture_ready_event.set()
                        break
                if self.frame_pipe_reader_end_reason == "running":
                    self.frame_pipe_reader_end_reason = "stopRequested"
        except EOFError as exc:
            if self._stop_event.is_set():
                self.frame_pipe_reader_end_reason = "stopRequested"
            elif self._classify_expected_external_close(exc):
                pass
            else:
                self.frame_pipe_reader_end_reason = "pipeClosed"
                self._last_error = str(exc)
                if not self._live_capture_ready and not self.fallback_reason:
                    self.fallback_reason = "rustFramePipeClosedBeforeFirstLiveFrame"
                if self._live_capture_ready:
                    self.mid_session_failure_reason = "pipeClosed"
                    logger.warning(f"Rust audio frame pipe stopped after {self.callback_count} frame(s): {exc}")
            self._first_frame_event.set()
            self._live_capture_ready_event.set()
        except AudioFrameProtocolError as exc:
            message = str(exc)
            if "sequence out of order" in message:
                self.frame_pipe_sequence_error_count += 1
                if not self.fallback_reason:
                    self.fallback_reason = "rustFramePipeSequenceError"
            elif "prebuffer frame arrived after live frame" in message:
                self.frame_pipe_protocol_error_count += 1
                if not self.fallback_reason:
                    self.fallback_reason = "rustFramePipePrebufferInterleaving"
            else:
                self.frame_pipe_protocol_error_count += 1
                if not self.fallback_reason:
                    self.fallback_reason = "rustFramePipeProtocolError"
            self.frame_pipe_reader_end_reason = "protocolError"
            self._last_error = message
            self._first_frame_event.set()
            self._live_capture_ready_event.set()
            if self._live_capture_ready:
                self.mid_session_failure_reason = self.fallback_reason or "protocolError"
                logger.warning(f"Rust audio frame pipe stopped after {self.callback_count} frame(s): {exc}")
        except Exception as exc:
            if self._stop_event.is_set():
                self.frame_pipe_reader_end_reason = "stopRequested"
            elif self._classify_expected_external_close(exc):
                pass
            else:
                self.frame_pipe_reader_end_reason = type(exc).__name__
                self._last_error = str(exc)
                if not self._live_capture_ready and not self.fallback_reason:
                    self.fallback_reason = "rustFramePipeReadError"
            self._first_frame_event.set()
            self._live_capture_ready_event.set()
            if (
                self._live_capture_ready
                and not self._stop_event.is_set()
                and self.frame_pipe_reader_end_reason not in {"externalHandoff", "externalHandoffPending"}
            ):
                self.mid_session_failure_reason = self.frame_pipe_reader_end_reason
                logger.warning(f"Rust audio frame pipe stopped after {self.callback_count} frame(s): {exc}")
        finally:
            self._stream.stop()
