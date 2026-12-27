from __future__ import annotations

import asyncio
import math
import os
import queue as _queue
import threading
import time
from contextlib import suppress
from functools import cached_property
from typing import TYPE_CHECKING

import numpy as np
from loguru import logger

from src.audio_devices import (
    build_input_endpoint_mappings,
    capture_endpoint_inventory,
    collect_native_capture_endpoint_inventory,
    match_input_endpoint,
    match_native_endpoint_by_label,
)
from src.config import Config
from src.device_monitor import get_device_guard_lock, mark_stream_started, mark_stream_stopped
from src.microphone_rust_source import (
    AudioFrameSource as AudioFrameSource,
    RustCaptureWavArtifact as RustCaptureWavArtifact,
    RustPrototypeFrameSource as RustPrototypeFrameSource,
    _hash_private_hint as _hash_private_hint,
)
from src.runtime.audio_frame_pipe import (
    AUDIO_FRAME_HEADER_LEN as AUDIO_FRAME_HEADER_LEN,
    AUDIO_FRAME_VERSION as AUDIO_FRAME_VERSION,
)
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.runtime.shell_ipc import call_shell_ipc as call_shell_ipc

try:
    import sounddevice as sd

    HAS_SOUNDDEVICE = True
except Exception:
    sd = None
    HAS_SOUNDDEVICE = False
    logger.warning("Sounddevice not available. Microphone input will be disabled.")

if TYPE_CHECKING:
    from pipecat.frames.frames import EndFrame, StartFrame

    from src.microphone_transport import MicrophoneTransport


_DEFAULT_AUDIO_QUEUE_CAPACITY = 512


def __getattr__(name: str):
    # Keep the existing frame and transport exports lazy. Native capture must
    # be able to open the frame pipe while the Pipecat import is still blocked.
    if name in {"StartFrame", "EndFrame", "InputAudioRawFrame", "BaseInputTransport", "TransportParams"}:
        from src import microphone_transport

        return getattr(microphone_transport, name)
    raise AttributeError(name)


def _select_best_mono_channel(
    indata: np.ndarray,
    previous_channel: int | None = None,
) -> tuple[np.ndarray, int | None]:
    """Pick the strongest channel and convert multichannel input to mono int16.

    Some Windows endpoints expose a silent/noisy channel next to the real mic
    signal. Averaging channels can cancel speech (phase issues), so we keep the
    strongest channel with mild hysteresis to avoid frequent channel flips.
    """
    if not isinstance(indata, np.ndarray) or indata.ndim != 2 or indata.shape[1] <= 1:
        return indata, previous_channel

    try:
        channel_energy = np.mean(np.square(indata.astype(np.float32)), axis=0)
    except Exception:
        channel_energy = np.zeros(indata.shape[1], dtype=np.float32)

    best_channel = int(np.argmax(channel_energy))
    chosen_channel = best_channel

    if previous_channel is not None and 0 <= previous_channel < indata.shape[1]:
        prev_energy = float(channel_energy[previous_channel])
        best_energy = float(channel_energy[best_channel])
        # Keep previous channel unless another one is clearly stronger.
        if prev_energy > 0.0 and best_energy < (prev_energy * 1.35):
            chosen_channel = previous_channel

    mono = indata[:, chosen_channel]
    mono = np.clip(mono, -32768, 32767).astype(np.int16) if mono.dtype != np.int16 else np.ascontiguousarray(mono)

    return mono.reshape(-1, 1), chosen_channel


def _requested_audio_engine() -> str:
    """Live microphone capture is Rust/WASAPI-only.

    ``SCRIBER_AUDIO_ENGINE`` is kept as a backwards-compatible diagnostic input,
    but it no longer selects a Python capture implementation.
    """
    requested = (os.getenv("SCRIBER_AUDIO_ENGINE", "rust-wasapi") or "").strip().lower()
    if requested in {"", "rust", "rust-wasapi", "rust-prototype", "python"}:
        return "rust-wasapi"
    logger.warning(f"Ignoring unsupported SCRIBER_AUDIO_ENGINE={requested!r}; using Rust/WASAPI")
    return "rust-wasapi"


_RUST_AUDIO_FALLBACK_LOCK = threading.Lock()
_RUST_AUDIO_FALLBACK_UNTIL = 0.0
_RUST_AUDIO_FALLBACK_REASON = ""


def _rust_audio_failure_cooldown_seconds() -> float:
    raw = os.getenv("SCRIBER_RUST_AUDIO_FAILURE_COOLDOWN_SEC", "60")
    try:
        value = float(raw)
        if not math.isfinite(value):
            return 60.0
        return max(0.0, min(3600.0, value))
    except TypeError, ValueError:
        return 60.0


def _rust_audio_fallback_circuit_state() -> dict:
    now = time.monotonic()
    with _RUST_AUDIO_FALLBACK_LOCK:
        remaining = max(0.0, _RUST_AUDIO_FALLBACK_UNTIL - now)
        open_ = remaining > 0.0
        reason = _RUST_AUDIO_FALLBACK_REASON if open_ else ""
    return {
        "open": open_,
        "reason": reason,
        "remainingSeconds": round(remaining, 3) if open_ else None,
    }


def rust_audio_fallback_circuit_diagnostics() -> dict:
    state = _rust_audio_fallback_circuit_state()
    return {
        "available": True,
        "open": bool(state.get("open")),
        "reason": str(state.get("reason") or ""),
        "remainingSeconds": state.get("remainingSeconds"),
        "cooldownSeconds": _rust_audio_failure_cooldown_seconds(),
    }


def _record_rust_audio_mid_session_failure(reason: str) -> None:
    reason = str(reason or "rustMidSessionFailure")
    cooldown = _rust_audio_failure_cooldown_seconds()
    if cooldown <= 0:
        return
    until = time.monotonic() + cooldown
    with _RUST_AUDIO_FALLBACK_LOCK:
        global _RUST_AUDIO_FALLBACK_UNTIL, _RUST_AUDIO_FALLBACK_REASON
        _RUST_AUDIO_FALLBACK_UNTIL = max(_RUST_AUDIO_FALLBACK_UNTIL, until)
        _RUST_AUDIO_FALLBACK_REASON = reason


def _rust_first_frame_timeout_seconds() -> float:
    # This is a failure deadline, never an unconditional startup delay. Warm
    # capture returns on its first live frame; allow Windows scheduling/device
    # startup some headroom instead of destroying a healthy capture at 500 ms.
    raw = os.getenv("SCRIBER_RUST_AUDIO_FIRST_FRAME_TIMEOUT_SEC", "3.0")
    try:
        value = float(raw)
        if not math.isfinite(value):
            return 3.0
        return max(0.05, min(10.0, value))
    except TypeError, ValueError:
        return 3.0


def _rust_audio_prebuffer_ms() -> int:
    try:
        return max(0, min(2000, int(getattr(Config, "MIC_PREBUFFER_MS", 0) or 0)))
    except TypeError, ValueError:
        return 0


def _rust_audio_device_selection_payload(
    device,
    *,
    sample_rate: int,
    channels: int,
    shell_call=None,
) -> dict:
    """Return redacted native endpoint hints for the opt-in Rust audio prototype."""

    configured_device = str(getattr(Config, "MIC_DEVICE", "default") or "default").strip() or "default"
    favorite_mic = str(getattr(Config, "FAVORITE_MIC", "") or "").strip()
    raw_device = str(device or "default").strip()
    resolved_non_default = raw_device not in {"", "default", "None"}
    result = {
        "devicePreference": str(device or "default"),
        "portAudioLabel": "",
        "nativeEndpointIdHash": None,
        "nativeDefaultInputEndpointIdHash": None,
        "nativeEndpointMatchConfidence": "none",
        "nativeEndpointMatchReason": "notResolved",
    }
    if configured_device in {"default", "None"} and not favorite_mic:
        result.update(
            {
                "devicePreference": "default",
                "nativeEndpointMatchConfidence": "default",
                "nativeEndpointMatchReason": "windowsDefaultEndpoint",
            }
        )
        return result
    if not HAS_SOUNDDEVICE or sd is None:
        result["nativeEndpointMatchReason"] = "sounddeviceUnavailable"
        return result

    try:
        native_endpoints = capture_endpoint_inventory(shell_call, collect_native_capture_endpoint_inventory)
        mappings = build_input_endpoint_mappings(
            sd,
            native_endpoints=native_endpoints,
            sample_rate=sample_rate,
            channels=channels,
        )
    except Exception as exc:
        result["nativeEndpointMatchReason"] = f"mappingFailed:{type(exc).__name__}"
        return result

    match = match_input_endpoint(mappings, raw_device)

    if match is None:
        endpoint = (
            match_native_endpoint_by_label(native_endpoints, favorite_mic or configured_device or raw_device)
            if resolved_non_default
            else None
        )
        if endpoint is not None:
            result.update(
                {
                    "portAudioLabel": favorite_mic or configured_device or raw_device,
                    "nativeEndpointIdHash": endpoint.endpoint_id_hash,
                    "nativeEndpointMatchConfidence": "name",
                    "nativeEndpointMatchReason": "nativeInventoryLabel",
                }
            )
            return result
        result["nativeEndpointMatchReason"] = (
            "nativeEndpointNotFound" if native_endpoints else "nativeInventoryUnavailable"
        )
        return result

    result.update(
        {
            "portAudioLabel": match.portaudio_name,
            "nativeEndpointIdHash": match.native_endpoint_id_hash,
            "nativeDefaultInputEndpointIdHash": match.native_default_input_endpoint_id_hash,
            "nativeEndpointMatchConfidence": match.match_confidence,
            "nativeEndpointMatchReason": match.match_reason,
        }
    )
    return result


class MicrophoneInput:
    """Own one native stream and its bounded queue across Pipecat setup."""

    def __init__(
        self,
        sample_rate=16000,
        channels=1,
        block_size=512,
        device="default",
        keep_alive=False,
        prewarm_manager=None,
        on_audio_level=None,
        on_ready=None,
        on_last_audio_chunk_sent=None,
        on_start_marker=None,
        on_provider_replay_fixture_consumed=None,
        capture_audio_preparation: dict | None = None,
        on_capture_wav_artifact=None,
        fresh_device_resolver=None,
    ):
        self._target_sample_rate = sample_rate
        self._target_channels = channels
        self._capture_channels = channels
        self.block_size = block_size
        self.device = device
        self.keep_alive = keep_alive
        self.prewarm_manager = prewarm_manager
        self.on_audio_level = on_audio_level
        self.on_ready = on_ready
        self.on_last_audio_chunk_sent = on_last_audio_chunk_sent
        self.on_start_marker = on_start_marker
        self.on_provider_replay_fixture_consumed = on_provider_replay_fixture_consumed
        self.capture_audio_preparation = (
            dict(capture_audio_preparation) if isinstance(capture_audio_preparation, dict) else None
        )
        self.on_capture_wav_artifact = on_capture_wav_artifact
        self._fresh_device_resolver = fresh_device_resolver
        self.stream = None
        self._frame_source: AudioFrameSource | None = None
        self._audio_engine = "rust-wasapi"
        self._frame_source_name = "rust-frame-pipe"
        self._audio_engine_fallback_reason = ""
        self._consumer_loop: asyncio.AbstractEventLoop | None = None
        self._queue_wakeup: asyncio.Event | None = None
        self._consumer_task = None
        # Serializes _audio_callback against itself. The prewarm path can invoke
        # this callback from the PortAudio thread (live frames) and the event loop
        # thread (prebuffer replay) concurrently; reentrant so the replay can hold
        # the lock while calling back into _audio_callback.
        self._callback_lock = threading.RLock()
        self._stopped = asyncio.Event()
        self._start_cancelled = threading.Event()
        # Visualizer gating (reduce noise-triggered movement)
        self._noise_floor_db = -70.0
        self._speech_active = False
        self._speech_hold_until = 0.0
        self._visual_level = 0.0
        self._channel_selection_interval_frames = 10
        self._audio_level_interval = 1.0 / 60.0
        self._stream_claimed = False
        self._pre_started = False
        self._reset_capture_state(running=False)

    @cached_property
    def transport(self) -> MicrophoneTransport:
        from src.microphone_transport import MicrophoneTransport

        return MicrophoneTransport(self, self._target_sample_rate, self._target_channels)

    def _create_audio_task(self):
        self.transport._create_audio_task()
        self._audio_in_queue = self.transport._audio_in_queue

    async def push_audio_frame(self, frame):
        await self.transport.push_audio_frame(frame)

    async def push_frame(self, frame, direction):
        await self.transport.push_frame(frame, direction)

    def _claim_active_stream(self) -> None:
        if self._stream_claimed:
            return
        mark_stream_started()
        self._stream_claimed = True

    def _release_active_stream(self) -> None:
        if not self._stream_claimed:
            return
        mark_stream_stopped()
        self._stream_claimed = False

    def _create_frame_source(self) -> AudioFrameSource:
        requested = _requested_audio_engine()
        self._requested_audio_engine = requested
        self._audio_engine_fallback_reason = ""
        circuit = _rust_audio_fallback_circuit_state()
        if circuit["open"]:
            reason = str(circuit.get("reason") or "rustMidSessionFailure")
            self._audio_engine_fallback_reason = f"rustCircuitOpen:{reason}"
            raise RuntimeError(
                "Rust audio fallback circuit is open; Python capture fallback has been removed "
                f"(reason={reason}, remaining={circuit.get('remainingSeconds')}s)"
            )
        return RustPrototypeFrameSource(
            sample_rate=self._target_sample_rate,
            target_channels=self._target_channels,
            block_size=self.block_size,
            device=self.device,
            prewarm_id=self._rust_prewarm_id,
            capture_route=(
                self._rust_prewarm_adoption.get("captureRoute")
                if isinstance(self._rust_prewarm_adoption, dict)
                else None
            ),
            audio_preparation=self.capture_audio_preparation,
            on_start_marker=self.on_start_marker,
            on_provider_replay_fixture_consumed=(self.on_provider_replay_fixture_consumed),
        )

    def _mark_start(self, marker: str, *, timestamp_ns: int | None = None) -> None:
        callback = self.on_start_marker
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

    def _open_and_start_frame_source(self) -> None:
        source = self._frame_source
        try:
            if source is None or source.stream is None:
                source = self._create_frame_source()
                self._frame_source = source
                if self._start_cancelled.is_set():
                    return
                source.open(self._audio_callback)
            self._sync_frame_source_state()
            if not self.stream:
                raise RuntimeError("Microphone frame source did not expose a stream handle")
            if not getattr(self.stream, "active", False):
                if self._source_owns_stream():
                    source.start()
                else:
                    self.stream.start()
            self._sync_frame_source_state()
            return
        except Exception as exc:
            reason = str(getattr(source, "fallback_reason", "") or type(exc).__name__)
            self._audio_engine_fallback_reason = f"rustCaptureFailed:{reason}"
            logger.error("Rust audio capture failed ({})", type(exc).__name__)
            # ``MicrophoneInput.start`` owns failed-start reconciliation.  Keep
            # the cleanup at that async boundary so native stop and prewarm
            # rollback happen once, in order, and off the event loop.
            raise

    def _sync_frame_source_state(self) -> None:
        source = self._frame_source
        if source is None:
            return
        self.stream = source.stream
        self._audio_engine = source.engine
        self._frame_source_name = source.name
        self._target_channels = int(getattr(source, "target_channels", self._target_channels))
        self._capture_channels = int(getattr(source, "capture_channels", self._capture_channels))
        fallback_reason = str(getattr(source, "fallback_reason", "") or "")
        if fallback_reason:
            if self._audio_engine_fallback_reason and self._audio_engine_fallback_reason != fallback_reason:
                self._audio_engine_fallback_reason = f"{self._audio_engine_fallback_reason};{fallback_reason}"
            else:
                self._audio_engine_fallback_reason = fallback_reason

    def _source_owns_stream(self) -> bool:
        return bool(
            self._frame_source is not None and self.stream is not None and self._frame_source.stream is self.stream
        )

    def cancel_pending_start(self) -> None:
        """Seal this session against late opens without interrupting an active drain."""
        self._start_cancelled.set()
        wake = getattr(self._frame_source, "cancel_pending_start", None)
        if not self._native_capture_ready and callable(wake):
            wake()

    async def pre_start_capture(self, *, startup_buffer_ms: int = 0, recording_prebuffer_ms: int = 0) -> None:
        """Promote and start native WASAPI capture before Pipecat StartFrame.

        Allows Rust prewarm promotion (~5-10 ms) to overlap Pipecat pipeline
        wiring while buffering early frames in ``self._queue``.
        """
        if self._pre_started or self._start_cancelled.is_set():
            return
        # Size by duration on cold startup. At 128 samples per block the
        # normal 512 slots cover only 4.096 seconds, including idle audio.
        capacity = _DEFAULT_AUDIO_QUEUE_CAPACITY
        blocks_per_ms = self._target_sample_rate / (1000 * self.block_size)
        if startup_buffer_ms:
            idle_blocks = math.ceil(Config.MIC_PREBUFFER_MS * blocks_per_ms)
            capacity = max(capacity, idle_blocks + 1 + math.ceil(startup_buffer_ms * blocks_per_ms))
        if recording_prebuffer_ms:
            # A manual cold start transfers a potentially full native ring
            # in one burst. Keep the live queue available while Silero loads.
            capacity += math.ceil(recording_prebuffer_ms * blocks_per_ms)
        self._init_capture_runtime_state(queue_capacity=capacity)
        await self._open_capture_source_async()
        self._pre_started = not self._start_cancelled.is_set()

    def require_intact_startup_audio(self) -> None:
        """Do not activate a provider with truncated or interrupted audio."""
        if self._capture_integrity_error:
            raise RuntimeError(f"Rust audio capture start failed: {self._capture_integrity_error}")
        if not self._pre_started or not self._accepting_audio or not getattr(self.stream, "active", False):
            raise RuntimeError("Rust audio capture start failed: microphoneStartupCaptureInterrupted")

    async def abort_start(self, *, resume_idle: bool) -> None:
        """Return a live producer when the import or pipeline constructor fails."""
        if not self._pre_started and not self._stream_claimed:
            # Opening owns rollback on failure. An interrupted first-frame
            # wait, however, can leave an opened producer for us to close.
            return
        manager = self.prewarm_manager
        keep_warm = resume_idle and Config.MIC_ALWAYS_ON and manager is not None
        demote = keep_warm and self.supports_in_place_prewarm_demotion()
        try:
            if keep_warm and not demote:
                # Preserve the normal overlap-first handoff on a fresh stream.
                manager.detach_active_capture()
                prepared = self.prepare_external_capture_handoff()
                resumed = False
                try:
                    resumed = await to_thread_cancellation_barrier(manager.resume_after_active_capture)
                finally:
                    if prepared:
                        if resumed:
                            self.confirm_external_capture_handoff()
                        else:
                            self.cancel_external_capture_handoff()
        finally:
            try:
                await self.stop(close_stream=True, demote_to_prewarm=demote)
            finally:
                self._pre_started = False
                if manager is not None and (demote or not keep_warm):
                    demoted_id, payload = self.demoted_prewarm_handoff()
                    if not demoted_id or not await to_thread_cancellation_barrier(
                        manager.adopt_demoted_prewarm, demoted_id, payload=payload
                    ):
                        manager.detach_active_capture()

    def _init_capture_runtime_state(self, *, queue_capacity: int = _DEFAULT_AUDIO_QUEUE_CAPACITY) -> None:
        self._consumer_loop = asyncio.get_running_loop()
        self._queue_wakeup = asyncio.Event()
        self._reset_capture_state(running=True, queue_capacity=queue_capacity)

    def _reset_capture_state(self, *, running: bool, queue_capacity: int = _DEFAULT_AUDIO_QUEUE_CAPACITY) -> None:
        self._queue = _queue.Queue(maxsize=queue_capacity)
        self._dropped_chunks = 0
        self._drained_chunks = 0
        self._native_capture_ready = False
        self._max_queue_depth = 0
        self._consumer_error = ""
        self._capture_integrity_error = ""
        self._consumer_last_state = "not_started"
        self._consumer_restart_pending = False
        self._consumer_restart_count = 0
        self._running = running
        self._accepting_audio = running
        self._active_capture_channel = None
        self._channel_selection_counter = 0
        self._last_audio_level_at = 0.0
        self._last_observed_rms = 0.0
        self._max_observed_rms = 0.0
        self._audio_level_sample_count = 0
        self._speech_observed = False
        self._speech_observed_count = 0
        self._last_speech_at = 0.0
        self._last_audio_chunk_sent_notified = False
        self._callback_count = 0
        self._last_callback_at = 0.0
        self._last_audio_frame_captured_ns = 0
        self._stream_started_at = 0.0
        self._last_status = ""
        self._last_callback_exception = ""
        self._last_health_restart_at = 0.0
        self._health_restart_count = 0
        self._health_restart_throttle_count = 0
        self._last_health_check_reason = ""
        self._last_health_failure_reason = ""
        self._last_health_restart_reason = ""
        self._last_health_restart_error = ""
        self._last_health_restart_throttled_reason = ""
        self._last_health_restart_throttle_remaining_seconds = None
        self._last_rust_audio_mid_session_failure_reason = ""
        self._prewarm_adoption_skipped_reason = ""
        self._rust_prewarm_adoption: dict | None = None
        self._rust_prewarm_id = ""
        self._requested_audio_engine = _requested_audio_engine()

    async def start(self, frame: StartFrame):
        """Start audio capture and feed frames into the transport queue."""
        if self._start_cancelled.is_set():
            return
        logger.debug(f"MicrophoneInput.start() called, device={self.device}")
        pre_started = self._pre_started
        if pre_started:
            self.require_intact_startup_audio()
        self._pre_started = False
        if not pre_started:
            self._init_capture_runtime_state()
        self._create_audio_task()
        self._consumer_task = asyncio.create_task(self._drain_queue(), name="microphone_drain")
        self._consumer_last_state = "running"
        self._consumer_task.add_done_callback(self._on_consumer_task_done)
        if pre_started:
            self._signal_queue_wakeup()
        else:
            await self._open_capture_source_async()

    async def _open_capture_source_async(self) -> None:
        try:
            cancel_requested = self._start_cancelled

            def open_capture_sequence() -> None:
                if cancel_requested.is_set():
                    return
                if self.keep_alive and self.prewarm_manager is not None:
                    adopted = None
                    self._prewarm_adoption_skipped_reason = ""
                    if (
                        self._requested_audio_engine == "rust-wasapi"
                        and getattr(self.prewarm_manager, "engine", "") == "rust-wasapi"
                    ):
                        try:
                            self._mark_start("prewarm_attach_started")
                            attached = self.prewarm_manager.attach_active_capture(
                                None,
                                sample_rate=self._target_sample_rate,
                                target_channels=self._target_channels,
                                block_size=self.block_size,
                                device=self.device,
                            )
                            prewarm_id = str(
                                (attached or {}).get("prewarmId") or (attached or {}).get("prewarm_id") or ""
                            )
                            if prewarm_id:
                                self._rust_prewarm_adoption = attached
                                self._rust_prewarm_id = prewarm_id
                            adopted = attached
                        except Exception as exc:
                            logger.debug(f"Could not attach Rust prewarm session: {exc}")
                            adopted = None
                        finally:
                            self._mark_start("prewarm_attach_done")
                        prewarm_id = str((adopted or {}).get("prewarmId") or (adopted or {}).get("prewarm_id") or "")
                        if prewarm_id:
                            self._rust_prewarm_adoption = adopted
                            self._rust_prewarm_id = prewarm_id
                            logger.info("Rust mic prewarm session will be adopted by capture")
                        else:
                            self._prewarm_adoption_skipped_reason = "rustPrewarmUnavailable"
                    else:
                        self._prewarm_adoption_skipped_reason = f"engine:{self._requested_audio_engine}"

                    if cancel_requested.is_set():
                        return

                    if not self._rust_prewarm_id:
                        try:
                            self.prewarm_manager.pause_for_active_capture()
                        except Exception as exc:
                            raise RuntimeError("Rust audio capture start failed: idle prewarm pause failed") from exc
                        if cancel_requested.is_set():
                            return
                        # The pause return value only says whether an idle
                        # stream existed. A lost stop receipt still owns it.
                        if getattr(self.prewarm_manager, "capture_pause_settled", False) is not True:
                            raise RuntimeError("Rust audio capture start failed: idle prewarm stop was not confirmed")
                        if callable(self._fresh_device_resolver):
                            self.device = self._fresh_device_resolver()
                        if cancel_requested.is_set():
                            return

                with get_device_guard_lock():
                    if cancel_requested.is_set():
                        return
                    self._open_and_start_frame_source()
                    if self.stream is None:
                        return
                    self._stream_started_at = time.monotonic()
                    self._claim_active_stream()

                if cancel_requested.is_set():
                    return

                if self._rust_prewarm_id and self.prewarm_manager is not None:
                    commit_adoption = getattr(
                        self.prewarm_manager,
                        "commit_active_capture",
                        None,
                    )
                    if callable(commit_adoption):
                        committed = commit_adoption(self._rust_prewarm_id)
                        if not committed:
                            raise RuntimeError(
                                "Rust mic prewarm adoption could not be committed after native capture started"
                            )

            # Collapse attach + open + commit into one bounded worker-thread hop
            # submitted directly via run_in_executor so the OS worker thread starts
            # immediately on the first pre_start_capture() tick (in parallel with
            # synchronous Pipecat pipeline setup), while honoring cancellation
            # between stages before rolling back.
            transition_future = asyncio.get_running_loop().run_in_executor(None, open_capture_sequence)
            _, pending_cancel = await await_with_delayed_cancellation(
                transition_future, cancel_requested=cancel_requested
            )
            if pending_cancel is not None:
                raise pending_cancel
            if cancel_requested.is_set():
                await self._rollback_prewarm_adoption_after_failed_start()
                return
            device_index = getattr(self._frame_source, "device_index", None)
            source_diagnostics = (
                self._frame_source.diagnostic_snapshot()
                if self._frame_source is not None and callable(getattr(self._frame_source, "diagnostic_snapshot", None))
                else {}
            )
            logger.info(
                "Rust microphone warm-start stages: route={}, selectionMs={}, captureStartMs={}, "
                "queueMs={}, transportMs={}, firstLiveWaitMs={}",
                source_diagnostics.get("captureRouteSource", "unknown"),
                source_diagnostics.get("deviceSelectionMs"),
                source_diagnostics.get("captureStartResponseMs"),
                source_diagnostics.get("captureStartQueueMs"),
                source_diagnostics.get("captureStartTransportMs"),
                source_diagnostics.get("firstLiveFrameWaitMs"),
            )
            logger.info(f"Microphone stream started (device={'default' if device_index is None else device_index})")
            self._native_capture_ready = True
            self._notify_ready_if_streaming()
        except asyncio.CancelledError:
            logger.debug("Microphone start cancelled; reconciling native audio ownership")
            try:
                await self.stop(close_stream=True)
            except Exception as cleanup_error:
                logger.debug(f"Microphone cancellation cleanup failed: {cleanup_error}")
            finally:
                await self._rollback_prewarm_adoption_after_failed_start()
            raise
        except Exception as e:
            logger.error("Microphone startup failed ({})", type(e).__name__)
            try:
                await self.stop(close_stream=True)
            finally:
                await self._rollback_prewarm_adoption_after_failed_start()
            # Re-raise to notify the pipeline that microphone initialization failed
            raise RuntimeError(f"Microphone initialization failed: {e}") from e

    def _notify_ready_if_streaming(self) -> None:
        # Either event can arrive first. A pre-started mic owns a native
        # queue before Pipecat exists. A direct open can already be feeding
        # Pipecat while the native first-live acknowledgement is in flight.
        if (
            not self._native_capture_ready
            or not self._drained_chunks
            or self._start_cancelled.is_set()
            or self._capture_integrity_error
            or self._consumer_task is None
            or self._consumer_task.done()
        ):
            return
        if self.on_ready:
            try:
                self.on_ready()
            except Exception as exc:
                logger.warning(f"on_ready callback error: {exc}")

    async def _rollback_prewarm_adoption_after_failed_start(self) -> None:
        if not self._rust_prewarm_id or self.prewarm_manager is None:
            return
        if callable(getattr(self._frame_source, "native_audio_stop_confirmed", None)) and (
            self.native_audio_stop_confirmed() is not True or getattr(self._frame_source, "sidecar_start_count", 0)
        ):
            # Only rejected opens can still have a valid idle lease. Once the
            # shell returned a stream, its Stop owns retirement, even on retry.
            return
        rollback_adoption = getattr(
            self.prewarm_manager,
            "rollback_active_capture",
            None,
        )
        if not callable(rollback_adoption):
            return
        try:
            await to_thread_cancellation_barrier(
                rollback_adoption,
                self._rust_prewarm_id,
            )
        except asyncio.CancelledError:
            # The transition itself has completed before the helper propagates
            # cancellation.  Preserve the caller's cancellation semantics.
            raise
        except Exception as rollback_error:
            logger.debug(f"Rust mic prewarm adoption rollback failed: {rollback_error}")

    def _audio_callback(self, indata, frames, time_info, status):
        # Serialized via reentrant lock: the prewarm path can drive this callback
        # from the PortAudio thread (live frames) and the event loop thread
        # (prebuffer replay) at the same time. The lock keeps channel-selection and
        # visualizer state consistent and preserves frame ordering into the queue.
        try:
            with self._callback_lock:
                self._process_audio_callback(indata, frames, time_info, status)
        except Exception as exc:
            # Never raise from PortAudio callback threads.
            self._last_callback_exception = str(exc)
            logger.debug(f"Audio callback exception ignored: {exc}")

    def _process_audio_callback(self, indata, frames, time_info, status):
        self._callback_count += 1
        if status:
            self._last_status = str(status)
            logger.warning(f"Audio status: {status}")
        if not self._accepting_audio:
            return

        self._last_audio_frame_captured_ns = time.perf_counter_ns()

        output_data = indata
        if (
            isinstance(indata, np.ndarray)
            and indata.ndim == 2
            and indata.shape[1] > self._target_channels
            and self._target_channels == 1
        ):
            self._channel_selection_counter += 1
            previous_channel = self._active_capture_channel
            should_rescan_channel = (
                previous_channel is None
                or previous_channel < 0
                or previous_channel >= indata.shape[1]
                or self._channel_selection_counter >= self._channel_selection_interval_frames
            )
            if should_rescan_channel:
                self._channel_selection_counter = 0
                output_data, chosen_channel = _select_best_mono_channel(
                    indata,
                    previous_channel,
                )
                if chosen_channel != previous_channel and chosen_channel is not None:
                    logger.debug(
                        "Microphone channel selection changed: {} -> {}",
                        previous_channel,
                        chosen_channel,
                    )
                self._active_capture_channel = chosen_channel
            else:
                mono = indata[:, previous_channel]
                if mono.dtype != np.int16:
                    mono = np.clip(mono, -32768, 32767).astype(np.int16)
                else:
                    mono = np.ascontiguousarray(mono)
                output_data = mono.reshape(-1, 1)

        audio_bytes = output_data.tobytes()
        # PortAudio is alive whenever it invokes us, regardless of whether the
        # frame is queued or dropped. Mark liveness for the watchdog here so a
        # full queue (slow consumer) is not misdiagnosed as a dead capture
        # stream — that would trigger a pointless stream restart. Real capture
        # stalls show up as the callback no longer firing at all.
        self._last_callback_at = time.monotonic()
        try:
            self._queue.put_nowait(audio_bytes)
            queue_depth = self._queue.qsize()
            self._max_queue_depth = max(self._max_queue_depth, queue_depth)
            self._signal_queue_wakeup()
        except _queue.Full as exc:
            self._dropped_chunks += 1
            self._capture_integrity_error = "microphoneAudioQueueOverflow"
            self._consumer_error = "RuntimeError: microphoneAudioQueueOverflow"
            self._running = False
            self._accepting_audio = False
            self._signal_queue_wakeup()
            logger.error(
                "Mic queue capacity exceeded; recording integrity failed closed (depth={}/{})",
                self._queue.qsize(),
                self._queue.maxsize,
            )
            raise RuntimeError(self._capture_integrity_error) from exc

        # Visualizer/input-warning calculation is capped to UI frame rate. The
        # raw audio still flows downstream on every callback.
        if self.on_audio_level:
            try:
                now = time.monotonic()
                if now - self._last_audio_level_at < self._audio_level_interval:
                    return
                self._last_audio_level_at = now
                # Optimized RMS: use int16 view directly, compute in float32 for speed
                # Use the exact frame we send downstream (after channel selection/downmix).
                samples = np.asarray(output_data).astype(np.int16, copy=False).ravel()
                # Use float32 for faster computation than float64
                rms = np.sqrt(np.mean(samples.astype(np.float32) ** 2)) / 32768.0

                # Speech-focused gating (dynamic noise floor + hysteresis)
                db = 20.0 * float(np.log10(rms + 1e-6))

                # Update noise floor: quick to drop, very slow to rise (avoid "locking out" speech)
                if (not self._speech_active) or (db < self._noise_floor_db + 3.0):
                    if db < self._noise_floor_db:
                        self._noise_floor_db = self._noise_floor_db * 0.8 + db * 0.2
                    elif db <= self._noise_floor_db + 1.0:
                        self._noise_floor_db = self._noise_floor_db * 0.98 + db * 0.02

                # Lower thresholds for responsive visualization
                threshold_high = max(self._noise_floor_db + 6.0, -58.0)
                threshold_low = threshold_high - 8.0
                abs_on_rms = 0.0007
                abs_off_rms = 0.00025

                if db >= threshold_high or rms >= abs_on_rms:
                    self._speech_active = True
                    self._speech_hold_until = now + 0.45
                elif (db <= threshold_low and rms <= abs_off_rms) and now >= self._speech_hold_until:
                    self._speech_active = False

                # Keep visualization continuous across syllables.
                rms_value = float(rms)
                self._last_observed_rms = rms_value
                self._max_observed_rms = max(self._max_observed_rms, rms_value)
                self._audio_level_sample_count += 1
                if self._speech_active:
                    self._speech_observed = True
                    self._speech_observed_count += 1
                    self._last_speech_at = now
                vis_target = float(rms) if self._speech_active else max(0.0, rms * 0.10)
                if vis_target > self._visual_level:
                    self._visual_level = self._visual_level * 0.25 + vis_target * 0.75
                else:
                    self._visual_level = self._visual_level * 0.70 + vis_target * 0.30
                self.on_audio_level(self._visual_level)
            except Exception:
                pass

    def prepare_external_capture_handoff(self) -> bool:
        """Prepare diagnostics for Tauri replacing the active capture sidecar."""
        prepare = getattr(self._frame_source, "prepare_external_stop", None)
        return bool(prepare()) if callable(prepare) else False

    def confirm_external_capture_handoff(self) -> None:
        confirm = getattr(self._frame_source, "confirm_external_stop", None)
        if callable(confirm):
            confirm()

    def cancel_external_capture_handoff(self) -> None:
        cancel = getattr(self._frame_source, "cancel_external_stop", None)
        if callable(cancel):
            cancel()

    def native_audio_stop_confirmed(self) -> bool | None:
        """Return the Rust producer's exact stop confirmation, if known."""

        source = self._frame_source
        if source is None:
            # No source means this transport never admitted a native producer.
            return True if self.stream is None and not self._stream_claimed else None
        confirmation = getattr(source, "native_audio_stop_confirmed", None)
        if not callable(confirmation):
            return None
        try:
            result = confirmation()
        except Exception:
            return None
        return result if result is True or result is False else None

    def startup_diagnostics(self) -> dict:
        """Content-free startup evidence retained after native cleanup."""
        source = self._frame_source
        snapshot = source.diagnostic_snapshot() if source is not None else {}
        details = {
            "prewarmRequested": bool(self._rust_prewarm_id),
            "prewarmAdopted": bool(snapshot.get("adoptedPrewarm")),
            "liveCaptureReady": snapshot.get("liveCaptureReady") is True,
            "sidecarStopConfirmed": (
                snapshot.get("sidecarStopConfirmed") if type(snapshot.get("sidecarStopConfirmed")) is bool else None
            ),
            "captureRouteSource": (
                snapshot.get("captureRouteSource")
                if snapshot.get("captureRouteSource") in {"prewarmLease", "freshResolution"}
                else "unknown"
            ),
        }
        for key in (
            "firstLiveFrameWaitMs",
            "deviceSelectionMs",
            "captureStartResponseMs",
            "captureStartQueueMs",
            "captureStartTransportMs",
            "captureStartTimeoutMs",
            "framePipeFramesRead",
            "framePipePrebufferFramesRead",
            "framePipeLiveFramesRead",
            "callbackCount",
        ):
            value = snapshot.get(key)
            details[key] = value if type(value) in {int, float} and math.isfinite(value) and value >= 0 else None
        timeout = getattr(source, "_first_frame_timeout_seconds", None)
        details["firstLiveFrameTimeoutMs"] = (
            timeout * 1000.0 if type(timeout) in {int, float} and math.isfinite(timeout) else None
        )
        return details

    def diagnostic_snapshot(self) -> dict:
        stream = self.stream
        source_snapshot = (
            self._frame_source.diagnostic_snapshot()
            if self._frame_source is not None
            else {
                "engine": self._audio_engine,
                "frameSource": self._frame_source_name,
                "hasStream": bool(stream),
                "streamActive": bool(stream and getattr(stream, "active", False)),
            }
        )
        rust_circuit = _rust_audio_fallback_circuit_state()
        return {
            "running": bool(self._running),
            "acceptingAudio": bool(self._accepting_audio),
            "engine": self._audio_engine,
            "requestedEngine": self._requested_audio_engine,
            "frameSource": self._frame_source_name,
            "engineFallbackReason": self._audio_engine_fallback_reason,
            "hasStream": bool(stream),
            "streamActive": bool(stream and getattr(stream, "active", False)),
            "usingPrewarmStream": False,
            "prewarmAdoptionSkippedReason": self._prewarm_adoption_skipped_reason,
            "rustPrewarmAdoption": self._redacted_rust_prewarm_adoption(),
            "streamClaimed": bool(self._stream_claimed),
            "sampleRate": int(self._target_sample_rate),
            "targetChannels": int(self._target_channels),
            "captureChannels": int(self._capture_channels),
            "blockSize": int(self.block_size),
            "device": str(self.device),
            "callbackCount": int(self._callback_count),
            "droppedFrameCount": int(self._dropped_chunks),
            "drainedFrameCount": int(self._drained_chunks),
            "audioQueueDepth": int(self._queue.qsize()),
            "audioQueueCapacity": int(self._queue.maxsize),
            "audioQueueMaxDepth": int(self._max_queue_depth),
            "consumerTaskState": self._consumer_task_state(),
            "consumerError": self._consumer_error,
            "captureIntegrityError": self._capture_integrity_error,
            "consumerRestartPending": bool(self._consumer_restart_pending),
            "consumerRestartCount": int(self._consumer_restart_count),
            "lastObservedRms": float(self._last_observed_rms),
            "maxObservedRms": float(self._max_observed_rms),
            "audioLevelSampleCount": int(self._audio_level_sample_count),
            "speechObserved": bool(self._speech_observed),
            "speechObservedCount": int(self._speech_observed_count),
            "lastSpeechAgoSeconds": (
                round(time.monotonic() - self._last_speech_at, 3) if self._last_speech_at > 0 else None
            ),
            "source": source_snapshot,
            "streamStartedAgoSeconds": (
                round(time.monotonic() - self._stream_started_at, 3) if self._stream_started_at > 0 else None
            ),
            "lastCallbackAgoSeconds": (
                round(time.monotonic() - self._last_callback_at, 3) if self._last_callback_at > 0 else None
            ),
            "lastStatus": self._last_status,
            "lastCallbackException": self._last_callback_exception,
            "healthRestartCount": int(self._health_restart_count),
            "healthRestartThrottleCount": int(self._health_restart_throttle_count),
            "lastHealthCheckReason": self._last_health_check_reason,
            "lastHealthFailureReason": self._last_health_failure_reason,
            "lastHealthRestartReason": self._last_health_restart_reason,
            "lastHealthRestartError": self._last_health_restart_error,
            "lastHealthRestartThrottledReason": self._last_health_restart_throttled_reason,
            "lastHealthRestartThrottleRemainingSeconds": self._last_health_restart_throttle_remaining_seconds,
            "lastRustAudioMidSessionFailureReason": self._last_rust_audio_mid_session_failure_reason,
            "rustAudioFallbackCircuitOpen": bool(rust_circuit.get("open")),
            "rustAudioFallbackCircuitReason": str(rust_circuit.get("reason") or ""),
            "rustAudioFallbackCircuitRemainingSeconds": rust_circuit.get("remainingSeconds"),
        }

    def provider_replay_capture_attestation(self) -> dict | None:
        source = self._frame_source
        snapshot = getattr(source, "provider_replay_capture_attestation", None)
        if not callable(snapshot):
            return None
        return snapshot()

    async def _deliver_capture_wav_artifact(self) -> None:
        take = getattr(self._frame_source, "take_capture_wav_artifact", None)
        artifact = take() if callable(take) else None
        if artifact is None:
            return
        if self._capture_integrity_error or not callable(self.on_capture_wav_artifact):
            await artifact.release_async()
            return
        try:
            accepted = bool(self.on_capture_wav_artifact(artifact))
        except Exception as exc:
            logger.debug(f"Rust capture WAV handoff failed: {exc}")
            accepted = False
        if not accepted:
            await artifact.release_async()

    def _redacted_rust_prewarm_adoption(self) -> dict | None:
        if not isinstance(self._rust_prewarm_adoption, dict):
            return None
        payload = dict(self._rust_prewarm_adoption)
        payload.setdefault("adopted", True)
        for key in ("prewarmId", "prewarm_id"):
            if key in payload:
                payload[f"{key}Hash"] = _hash_private_hint(str(payload.pop(key) or ""))
        return payload

    def ensure_stream_health(
        self,
        *,
        reason: str = "watchdog",
        max_callback_gap_seconds: float | None = None,
        min_restart_interval_seconds: float = 15.0,
    ) -> bool:
        if self._capture_integrity_error:
            self._last_health_failure_reason = "captureIntegrityFailure"
            return False
        if not self._running:
            return True
        self._last_health_check_reason = str(reason or "watchdog")

        if self._consumer_task_state() == "failed":
            self._last_health_failure_reason = "consumerFailed"
            self._schedule_consumer_restart()
            logger.warning(
                "Mic watchdog scheduled audio queue consumer recovery ({})",
                reason,
            )
            return False

        stream = self.stream
        active = bool(stream and getattr(stream, "active", False))
        if stream and not active:
            self._release_active_stream()
        now = time.monotonic()
        callback_stale = max_callback_gap_seconds is not None and (
            (self._last_callback_at > 0 and now - self._last_callback_at > max_callback_gap_seconds)
            or (
                self._last_callback_at <= 0
                and self._stream_started_at > 0
                and now - self._stream_started_at > max_callback_gap_seconds
            )
        )

        if active and not callback_stale:
            return True
        if not stream:
            self._last_health_failure_reason = "missingStream"
            logger.warning(f"Mic watchdog found missing capture stream while recording ({reason})")
            return False
        if not active:
            health_failure_reason = "inactiveStream"
        elif self._last_callback_at <= 0:
            health_failure_reason = "noCallbacksAfterStart"
        else:
            health_failure_reason = "staleCallbacks"
        self._last_health_failure_reason = health_failure_reason
        if now - self._last_health_restart_at < min_restart_interval_seconds:
            elapsed = max(0.0, now - self._last_health_restart_at)
            remaining = max(0.0, float(min_restart_interval_seconds) - elapsed)
            self._health_restart_throttle_count += 1
            self._last_health_restart_throttled_reason = f"{reason or 'watchdog'}:{health_failure_reason}"
            self._last_health_restart_throttle_remaining_seconds = round(remaining, 3)
            logger.debug(
                "Microphone capture stream restart throttled "
                f"({reason}, failure={health_failure_reason}, remaining={remaining:.3f}s)"
            )
            return False

        self._last_health_restart_at = now
        source_owns_stream = self._source_owns_stream()
        try:
            with get_device_guard_lock():
                if source_owns_stream and (callback_stale or not active):
                    mid_session_failure = str(getattr(self._frame_source, "mid_session_failure_reason", "") or "")
                    if mid_session_failure and getattr(self._frame_source, "engine", "") == "rust-wasapi":
                        self._last_rust_audio_mid_session_failure_reason = mid_session_failure
                        _record_rust_audio_mid_session_failure(mid_session_failure)
                        self._audio_engine_fallback_reason = f"rustWasapiMidSessionFailure:{mid_session_failure}"
                        logger.warning(
                            "Rust audio mid-session failure recorded; "
                            f"next recording will fail fast during cooldown ({mid_session_failure})"
                        )
                    try:
                        self._frame_source.stop(close=False)
                    except Exception as exc:
                        logger.debug("Microphone frame-source restart cleanup failed: {}", type(exc).__name__)
                elif active and callback_stale:
                    try:
                        stream.stop()
                    except Exception as exc:
                        logger.debug("Microphone stream restart cleanup failed: {}", type(exc).__name__)
                if source_owns_stream:
                    self._frame_source.start()
                    self._sync_frame_source_state()
                    stream = self.stream
                else:
                    stream.start()
                self._stream_started_at = time.monotonic()
                self._last_callback_at = 0.0
                self._claim_active_stream()
            self._health_restart_count += 1
            self._last_health_restart_reason = str(reason or "watchdog")
            self._last_health_restart_error = ""
            self._last_health_restart_throttled_reason = ""
            self._last_health_restart_throttle_remaining_seconds = None
            logger.warning(
                "Microphone capture stream restarted "
                f"({reason}, failure={health_failure_reason}, was_active={active}, "
                f"stale_callbacks={callback_stale})"
            )
            return bool(getattr(stream, "active", False))
        except Exception as exc:
            self._last_callback_exception = str(exc)
            self._last_health_restart_error = str(exc)
            if not bool(getattr(stream, "active", False)):
                self._release_active_stream()
            logger.warning(f"Microphone capture stream restart failed ({reason}): {exc}")
            return False

    def request_stop_from_external_error(self, *, reason: str = "external_error") -> None:
        """Stop queueing frames immediately; async teardown releases WASAPI.

        This method is safe to call from Pipecat's event-loop processor path.
        It deliberately avoids the device guard, shell IPC, and thread joins.
        """

        logger.warning(f"Microphone capture stop requested by pipeline error ({reason})")
        self.cancel_pending_start()
        self._running = False
        self._accepting_audio = False
        self._signal_queue_wakeup()

    def _signal_queue_wakeup(self) -> None:
        loop = self._consumer_loop
        wakeup = self._queue_wakeup
        if loop is None or wakeup is None or loop.is_closed():
            return
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(wakeup.set)

    def _consumer_task_state(self) -> str:
        task = self._consumer_task
        if task is None:
            return self._consumer_last_state
        if task.cancelled():
            return "cancelled"
        if not task.done():
            return "running"
        try:
            return "failed" if task.exception() is not None else "completed"
        except asyncio.CancelledError:
            return "cancelled"

    def _on_consumer_task_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            self._consumer_last_state = "cancelled"
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            self._consumer_last_state = "cancelled"
            return
        if error is None:
            self._consumer_last_state = "completed"
            return
        self._consumer_last_state = "failed"
        self._consumer_error = f"{type(error).__name__}: {error}"
        logger.error("Microphone audio queue consumer failed: {}", self._consumer_error)

    def _schedule_consumer_restart(self) -> None:
        loop = self._consumer_loop
        if loop is None or loop.is_closed() or not self._running:
            return
        with self._callback_lock:
            if self._consumer_restart_pending:
                return
            self._consumer_restart_pending = True

        def restart() -> None:
            with self._callback_lock:
                self._consumer_restart_pending = False
                current = self._consumer_task
                if not self._running or (current is not None and not current.done()):
                    return
                task = loop.create_task(
                    self._drain_queue(),
                    name="microphone_drain_recovery",
                )
                self._consumer_task = task
                self._consumer_last_state = "running"
                self._consumer_restart_count += 1
                task.add_done_callback(self._on_consumer_task_done)

        try:
            loop.call_soon_threadsafe(restart)
        except RuntimeError:
            with self._callback_lock:
                self._consumer_restart_pending = False

    async def _next_queued_audio(self):
        while True:
            try:
                return self._queue.get_nowait()
            except _queue.Empty:
                if not self._accepting_audio:
                    return None

                wakeup = self._queue_wakeup
                if wakeup is None:
                    await asyncio.sleep(0)
                    continue

                # Clear first, then check the queue again so a producer cannot
                # race between the empty check and the wait.
                wakeup.clear()
                try:
                    return self._queue.get_nowait()
                except _queue.Empty:
                    await wakeup.wait()

    async def _drain_queue(self):
        from src.microphone_transport import InputAudioRawFrame

        # Ensure audio queue exists (BaseInputTransport creates it in _create_audio_task)
        if not hasattr(self, "_audio_in_queue") or self._audio_in_queue is None:
            self._create_audio_task()
        # Wait for queue to be available and start frame delivered downstream
        # Polling is intentional: the queue is created by pipecat's
        # BaseInputTransport, which exposes no readiness event to await.
        while not hasattr(self, "_audio_in_queue") or self._audio_in_queue is None:  # noqa: ASYNC110
            await asyncio.sleep(0.01)

        try:
            while True:
                data = await self._next_queued_audio()
                if data is None:
                    break
                try:
                    frame = InputAudioRawFrame(
                        audio=data,
                        sample_rate=self._target_sample_rate,
                        num_channels=self._target_channels,
                    )
                    await self.push_audio_frame(frame)
                    self._drained_chunks += 1
                    if self._drained_chunks == 1:
                        self._notify_ready_if_streaming()
                finally:
                    self._queue.task_done()
            if self._capture_integrity_error:
                raise RuntimeError(self._capture_integrity_error)
            self._notify_last_audio_chunk_sent()
        except asyncio.CancelledError:
            # Clean up audio stream on cancellation
            self._running = False
            self._accepting_audio = False
            try:
                await to_thread_cancellation_barrier(
                    self._stop_capture_source_blocking,
                    close_stream=True,
                )
            except Exception as exc:
                logger.debug(f"Microphone cancellation cleanup warning: {exc}")
            raise  # Re-raise to properly complete cancellation

    def _notify_last_audio_chunk_sent(self) -> None:
        if self._last_audio_chunk_sent_notified:
            return
        self._last_audio_chunk_sent_notified = True
        if not self.on_last_audio_chunk_sent:
            return
        try:
            self.on_last_audio_chunk_sent()
        except Exception as exc:
            logger.debug(f"Microphone last-chunk callback failed: {exc}")

    def supports_in_place_prewarm_demotion(self) -> bool:
        source = self._frame_source
        return bool(source is not None and getattr(source, "wasapi_client_reused", False))

    def demoted_prewarm_handoff(self) -> tuple[str, dict | None]:
        source = self._frame_source
        if source is None:
            return "", None
        return (
            str(getattr(source, "demoted_prewarm_id", "") or ""),
            getattr(source, "demoted_prewarm_payload", None),
        )

    async def stop(
        self,
        frame: EndFrame | None = None,
        *,
        close_stream: bool | None = None,
        demote_to_prewarm: bool = False,
    ):
        await self.stop_capture_for_finalization(
            close_stream=close_stream,
            demote_to_prewarm=demote_to_prewarm,
        )
        audio_queue = getattr(self, "_audio_in_queue", None)
        if audio_queue is not None and callable(getattr(audio_queue, "join", None)):
            try:
                await asyncio.wait_for(audio_queue.join(), timeout=1.0)
            except TimeoutError:
                self._capture_integrity_error = "microphoneDownstreamDrainTimeout"
                self._consumer_error = "RuntimeError: microphoneDownstreamDrainTimeout"
        if frame is not None or "transport" in vars(self):
            await self.transport.stop_transport(frame)
        if self._capture_integrity_error:
            raise RuntimeError(self._capture_integrity_error)

    def _stop_capture_source_blocking(
        self,
        *,
        close_stream: bool,
        demote_to_prewarm: bool = False,
    ) -> None:
        """Synchronously release native capture while holding the device guard.

        Callers from async code must run this through
        ``to_thread_cancellation_barrier`` so a slow native stop or device
        lock never stalls the backend event loop and cannot be abandoned by
        task cancellation.
        """

        stop_error: Exception | None = None
        with get_device_guard_lock():
            source = self._frame_source
            source_stream = source.stream if source is not None else None
            # A closed wrapper may still retain a timed-out native stop ID.
            # Keep retrying that producer even after both stream handles vanish.
            source_owns_partial_open = bool(
                source is not None and (self.stream is None or source_stream is self.stream)
            )
            if source_owns_partial_open:
                try:
                    if demote_to_prewarm:
                        source.stop(close=close_stream, demote_to_prewarm=True)
                    else:
                        source.stop(close=close_stream)
                except Exception as exc:
                    stop_error = exc
                finally:
                    self._sync_frame_source_state()
            elif self.stream:
                try:
                    self.stream.stop()
                    if close_stream:
                        self.stream.close()
                        self.stream = None
                except Exception as exc:
                    self._release_active_stream()
                    raise RuntimeError("microphoneCaptureStopFailed") from exc
            self._release_active_stream()

        if (
            source_owns_partial_open
            and self._rust_prewarm_id
            and not self._native_capture_ready
            and getattr(source, "sidecar_start_count", 0)
            and self.native_audio_stop_confirmed() is True
        ):
            # Release the device guard before taking the prewarm state lock.
            # A confirmed Stop can return a demotion even after an EOS error.
            self.prewarm_manager.rollback_active_capture(self._rust_prewarm_id, consumed=True)
        if stop_error is not None:
            error_code = str(getattr(source, "terminal_integrity_error", "") or "microphoneCaptureStopFailed")
            raise RuntimeError(error_code) from stop_error

    async def stop_capture_for_finalization(
        self,
        *,
        close_stream: bool | None = None,
        demote_to_prewarm: bool = False,
    ):
        """Stop the physical capture source while leaving downstream frames alive.

        Segmented STT providers need a clean "no more microphone frames" point
        before Scriber emits the synthetic UserStoppedSpeakingFrame that triggers
        upload/transcription. Calling BaseInputTransport.stop() here would cancel
        Pipecat's audio task and can race the final STT frame, so final pipeline
        termination remains the caller's responsibility.
        """
        # Stop watchdog/restart work immediately, but keep accepting callback
        # frames and keep the consumer open until native Stop has drained and
        # the Rust frame reader has observed its terminal EOS.
        self.cancel_pending_start()
        self._running = False

        # OPTIMIZED: Always stop stream to prevent CPU usage and buffer overflow
        # With keep_alive: pause stream (fast restart via stream.start())
        # Without keep_alive: close stream entirely
        should_close_stream = (not self.keep_alive) if close_stream is None else bool(close_stream)
        stop_completed_ns = 0
        try:
            await to_thread_cancellation_barrier(
                self._stop_capture_source_blocking,
                close_stream=should_close_stream,
                demote_to_prewarm=demote_to_prewarm,
            )
        except Exception as exc:
            if not self._capture_integrity_error:
                self._capture_integrity_error = str(exc) or "microphoneCaptureStopFailed"
            if not self._consumer_error:
                self._consumer_error = f"{type(exc).__name__}: {exc}"
        finally:
            stop_completed_ns = time.perf_counter_ns()
            source_markers = getattr(self._frame_source, "sidecar_timing_markers", {})
            if not isinstance(source_markers, dict):
                source_markers = {}
            if "last_audio_frame_captured" not in source_markers and self._last_audio_frame_captured_ns > 0:
                self._mark_start(
                    "last_audio_frame_captured",
                    timestamp_ns=self._last_audio_frame_captured_ns,
                )
            if "capture_stopped" not in source_markers:
                self._mark_start("capture_stopped", timestamp_ns=stop_completed_ns)
            self._accepting_audio = False
            self._signal_queue_wakeup()

        # Wait for consumer task with timeout
        if self._consumer_task:
            task, self._consumer_task = self._consumer_task, None
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=1.0)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if not self._capture_integrity_error:
                    self._capture_integrity_error = "microphoneQueueDrainTimeout"
            except Exception as exc:
                if not self._consumer_error:
                    self._consumer_error = f"{type(exc).__name__}: {exc}"
                if not self._capture_integrity_error:
                    self._capture_integrity_error = "microphoneQueueConsumerFailed"
                logger.debug(f"Microphone queue consumer cleanup warning: {exc}")
        elif self._consumer_last_state == "not_started":
            # A stopped/failed startup may have buffered PCM before Pipecat
            # attached. Even a retained native cleanup owner must drop it.
            with self._callback_lock:
                self._queue = _queue.Queue(maxsize=self._queue.maxsize)

        self._stopped.set()
        await self._deliver_capture_wav_artifact()
        if self._capture_integrity_error:
            raise RuntimeError(self._capture_integrity_error)
