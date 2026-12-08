from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hashlib
import hmac
import os
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_DEFINITION as _AZURE_REPLAY_DEFINITION,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_INPUT_SAMPLE_RATE as _AZURE_REPLAY_INPUT_SAMPLE_RATE,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_OUTPUT_SAMPLE_RATE as _AZURE_REPLAY_OUTPUT_SAMPLE_RATE,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_REFERENCE_CACHE as _AZURE_REPLAY_REFERENCE_CACHE,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_REFERENCE_CACHE_BYTES as _AZURE_REPLAY_REFERENCE_CACHE_BYTES,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_REFERENCE_CACHE_LOCK as _AZURE_REPLAY_REFERENCE_CACHE_LOCK,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_REFERENCE_CACHE_MAX_BYTES as _AZURE_REPLAY_REFERENCE_CACHE_MAX_BYTES,
)
from src.runtime.provider_replay_transports import (
    _AZURE_REPLAY_URL as _AZURE_REPLAY_URL,
)
from src.runtime.provider_replay_transports import (
    PROVIDER_REPLAY_AZURE_REGION as PROVIDER_REPLAY_AZURE_REGION,
)
from src.runtime.provider_replay_transports import (
    LocalSonioxReplayServer as LocalSonioxReplayServer,
)
from src.runtime.provider_replay_transports import (
    _azure_replay_block_tail_duration_ms as _azure_replay_block_tail_duration_ms,
)
from src.runtime.provider_replay_transports import (
    _azure_replay_block_tail_frames as _azure_replay_block_tail_frames,
)
from src.runtime.provider_replay_transports import (
    _azure_replay_reference_cache_get as _azure_replay_reference_cache_get,
)
from src.runtime.provider_replay_transports import (
    _azure_replay_reference_cache_put as _azure_replay_reference_cache_put,
)
from src.runtime.provider_replay_transports import (
    _azure_replay_reference_decode as _azure_replay_reference_decode,
)
from src.runtime.provider_replay_transports import (
    _load_authoritative_azure_replay_pcm as _load_authoritative_azure_replay_pcm,
)
from src.runtime.provider_replay_transports import (
    _ObservedSonioxMessages as _ObservedSonioxMessages,
)
from src.runtime.provider_replay_transports import (
    _provider_replay_capture_block_size_frames as _provider_replay_capture_block_size_frames,
)
from src.runtime.provider_replay_transports import (
    _read_azure_replay_mp3_fully as _read_azure_replay_mp3_fully,
)
from src.runtime.provider_replay_transports import (
    _read_binary_source_fully as _read_binary_source_fully,
)
from src.runtime.provider_replay_transports import (
    _run_azure_replay_ffmpeg_pipe as _run_azure_replay_ffmpeg_pipe,
)
from src.runtime.provider_replay_transports import (
    _speechmatics_replay_json_v2 as _speechmatics_replay_json_v2,
)
from src.runtime.provider_replay_transports import (
    _validate_azure_replay_mp3 as _validate_azure_replay_mp3,
)
from src.runtime.provider_replay_transports import (
    _validate_speechmatics_replay_wav as _validate_speechmatics_replay_wav,
)
from src.runtime.provider_replay_transports import (
    create_azure_mai_replay_transport as create_azure_mai_replay_transport,
)
from src.runtime.provider_replay_transports import (
    create_speechmatics_batch_replay_transport as create_speechmatics_batch_replay_transport,
)
from src.runtime.provider_replay_transports import (
    install_soniox_replay_receive_observer as install_soniox_replay_receive_observer,
)
from src.runtime.provider_replay_transports import (
    prewarm_azure_mai_replay_validation as prewarm_azure_mai_replay_validation,
)

PROVIDER_REPLAY_RUN_ID_ENV = "SCRIBER_B7_PROVIDER_REPLAY_RUN_ID"
PROVIDER_REPLAY_FIXTURE_DURATION_MS_ENV = "SCRIBER_B7_PROVIDER_REPLAY_FIXTURE_DURATION_MS"
PROVIDER_REPLAY_FIXTURE_PCM_SHA256_ENV = "SCRIBER_B7_PROVIDER_REPLAY_FIXTURE_PCM_SHA256"
PROVIDER_REPLAY_MANUAL_STOP_ENV = "SCRIBER_B7_PROVIDER_REPLAY_MANUAL_STOP"
PROVIDER_REPLAY_POST_PROCESSING_ENV = "SCRIBER_B7_PROVIDER_REPLAY_POST_PROCESSING"
PROVIDER_REPLAY_FIXTURE_PCM_PATH_ENV = "SCRIBER_RUST_AUDIO_SYNTHETIC_MIC_PCM_S16LE_48000_MONO_PATH"
PROVIDER_REPLAY_RUNTIME_MODE = "tauri-supervised"
PROVIDER_REPLAY_LAUNCH_KIND = "sidecar"
PROVIDER_REPLAY_PARENT_EXE = "scriber-desktop.exe"
PROVIDER_REPLAY_CONTRACT_VERSION = 1
PROVIDER_REPLAY_DEFAULT_TTL_SECONDS = 60.0
PROVIDER_REPLAY_MAX_ENTRIES = 256
PROVIDER_REPLAY_PROVIDERS = frozenset({"microsoft", "soniox", "speechmatics"})
PROVIDER_REPLAY_DEFAULT_FIXTURE_DURATION_MS = 350
PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS = 600_000
PROVIDER_REPLAY_MANUAL_STOP_VISIBLE_HOLD_SECONDS = 0.75

# These phrases are product-owned, immutable benchmark fixtures. The control
# plane never accepts transcript text from a caller. Keeping one fixed phrase
# per provider also lets the external observer prove the visible suffix without
# sending user content through the installed backend.
_PROVIDER_REPLAY_TEXT = {
    "microsoft": "Scriber deterministic Microsoft provider replay.",
    "soniox": "Scriber deterministic Soniox provider replay.",
    "speechmatics": "Scriber deterministic Speechmatics provider replay.",
}

_MARKER_SOURCES = {
    "activation_received": "tauri_activation_boundary",
    "hotkey_received": "tauri_global_shortcut",
    "button_received": "tauri_ui_command",
    "recording_state_visible": "installed_backend_state_event",
    "stop_requested": "installed_backend_stop_event",
    "provider_response_complete": "installed_backend_provider_event",
    "last_final_token_received": "installed_backend_provider_event",
    "recording_state_transcribing_emitted": "installed_backend_state_event",
    "session_finished_emitted": "installed_backend_session_event",
    "clipboard_set": "installed_backend_injector_event",
    "paste": "installed_backend_injector_event",
    "injection_callback_completed": "installed_backend_injector_event",
}

_PROVIDER_REPLAY_ERROR_CODES = frozenset(
    {
        "arm_failed",
        "capture_timeout",
        "expired",
        "manual_stop_missing",
        "pipeline_failed",
        "provider_failed",
        "shutdown",
        "target_mismatch",
    }
)

_CAPTURE_ATTESTATION_READER_FIELDS = (
    "fixturePcmSha256",
    "capturedPcmSha256",
    "sampleRate",
    "channels",
    "sampleWidthBytes",
    "fixturePayloadBytesRead",
    "fixtureAudioFramesRead",
    "payloadBytesRead",
    "audioFramesRead",
    "trailingZeroFrames",
    "expectedTrailingZeroFrames",
    "captureBlockSizeFrames",
    "exactFixtureEndAccepted",
    "eosFramesRead",
    "eosObserved",
    "sidecarEosWritten",
    "droppedFrameCount",
    "sequenceErrorCount",
    "protocolErrorCount",
    "prebufferAfterLiveCount",
    "readerEndReason",
    "tailKind",
    "fixturePrefixMatched",
    "tailAllZero",
)

if sys.platform == "win32":
    _QPC_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _QPC_COUNTER = _QPC_KERNEL32.QueryPerformanceCounter
    _QPC_COUNTER.argtypes = [ctypes.POINTER(ctypes.c_longlong)]
    _QPC_COUNTER.restype = ctypes.c_int
    _QPC_FREQUENCY = _QPC_KERNEL32.QueryPerformanceFrequency
    _QPC_FREQUENCY.argtypes = [ctypes.POINTER(ctypes.c_longlong)]
    _QPC_FREQUENCY.restype = ctypes.c_int
else:
    _QPC_COUNTER = None
    _QPC_FREQUENCY = None


class ProviderReplayError(RuntimeError):
    """Base class for fail-closed benchmark replay state errors."""


class ProviderReplayDisabled(ProviderReplayError):
    pass


class ProviderReplayNotFound(ProviderReplayError):
    pass


class ProviderReplayConflict(ProviderReplayError):
    pass


class ProviderReplayCapacityError(ProviderReplayError):
    pass


def canonical_replay_uuid(value: str | None) -> str | None:
    try:
        parsed = UUID(str(value or "").strip())
    except AttributeError, TypeError, ValueError:
        return None
    if parsed.int == 0:
        return None
    return parsed.hex


def _process_generation_fingerprint(
    *,
    backend_pid: int,
    backend_creation_time_100ns: int,
    parent_pid: int,
    parent_creation_time_100ns: int,
) -> str:
    material = (
        "scriber-provider-replay-process-v1\0"
        f"{backend_pid}\0{backend_creation_time_100ns}\0"
        f"{parent_pid}\0{parent_creation_time_100ns}"
    ).encode("ascii")
    return hashlib.sha256(material).hexdigest()


def _windows_process_identity(process_id: int) -> tuple[str, int] | None:
    """Return basename and creation FILETIME for a live Windows process."""

    if sys.platform != "win32" or process_id <= 0:
        return None

    from ctypes import wintypes

    process_query_limited_information = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(
        process_query_limited_information,
        False,
        process_id,
    )
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32_768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None

        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        creation_100ns = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        if creation_100ns <= 0:
            return None
        return Path(buffer.value).name.casefold(), creation_100ns
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class ProviderReplayRuntimeGate:
    enabled: bool
    reason: str
    run_id: str | None = None
    process_generation_fingerprint: str | None = None

    @classmethod
    def disabled(cls, reason: str) -> ProviderReplayRuntimeGate:
        return cls(enabled=False, reason=reason)

    @classmethod
    def evaluate(
        cls,
        *,
        raw_run_id: str | None,
        frozen: bool,
        runtime_mode: str | None,
        launch_kind: str | None,
        platform: str,
        backend_pid: int,
        backend_creation_time_100ns: int | None,
        parent_pid: int,
        parent_executable_name: str | None,
        parent_creation_time_100ns: int | None,
    ) -> ProviderReplayRuntimeGate:
        run_id = canonical_replay_uuid(raw_run_id)
        if run_id is None:
            return cls.disabled("run_id_missing_or_invalid")
        if not frozen:
            return cls.disabled("backend_not_frozen")
        if runtime_mode != PROVIDER_REPLAY_RUNTIME_MODE:
            return cls.disabled("runtime_mode_not_tauri_supervised")
        if launch_kind != PROVIDER_REPLAY_LAUNCH_KIND:
            return cls.disabled("launch_kind_not_sidecar")
        if platform != "win32":
            return cls.disabled("platform_not_windows")
        if parent_pid <= 0 or backend_pid <= 0:
            return cls.disabled("process_identity_unavailable")
        if str(parent_executable_name or "").casefold() != PROVIDER_REPLAY_PARENT_EXE:
            return cls.disabled("direct_parent_not_scriber_desktop")
        if not backend_creation_time_100ns or not parent_creation_time_100ns:
            return cls.disabled("process_generation_unavailable")
        fingerprint = _process_generation_fingerprint(
            backend_pid=backend_pid,
            backend_creation_time_100ns=backend_creation_time_100ns,
            parent_pid=parent_pid,
            parent_creation_time_100ns=parent_creation_time_100ns,
        )
        return cls(
            enabled=True,
            reason="enabled",
            run_id=run_id,
            process_generation_fingerprint=fingerprint,
        )

    @classmethod
    def from_environment(cls) -> ProviderReplayRuntimeGate:
        raw_run_id = os.getenv(PROVIDER_REPLAY_RUN_ID_ENV)
        if canonical_replay_uuid(raw_run_id) is None:
            return cls.disabled("run_id_missing_or_invalid")
        if not bool(getattr(sys, "frozen", False)):
            return cls.disabled("backend_not_frozen")
        if os.getenv("SCRIBER_RUNTIME_MODE") != PROVIDER_REPLAY_RUNTIME_MODE:
            return cls.disabled("runtime_mode_not_tauri_supervised")
        if os.getenv("SCRIBER_BACKEND_LAUNCH_KIND") != PROVIDER_REPLAY_LAUNCH_KIND:
            return cls.disabled("launch_kind_not_sidecar")
        if sys.platform != "win32":
            return cls.disabled("platform_not_windows")
        backend_pid = os.getpid()
        parent_pid = os.getppid()
        backend_identity = _windows_process_identity(backend_pid)
        parent_identity = _windows_process_identity(parent_pid)
        return cls.evaluate(
            raw_run_id=raw_run_id,
            frozen=bool(getattr(sys, "frozen", False)),
            runtime_mode=os.getenv("SCRIBER_RUNTIME_MODE"),
            launch_kind=os.getenv("SCRIBER_BACKEND_LAUNCH_KIND"),
            platform=sys.platform,
            backend_pid=backend_pid,
            backend_creation_time_100ns=(backend_identity[1] if backend_identity is not None else None),
            parent_pid=parent_pid,
            parent_executable_name=(parent_identity[0] if parent_identity is not None else None),
            parent_creation_time_100ns=(parent_identity[1] if parent_identity is not None else None),
        )


def windows_qpc_snapshot() -> tuple[int, int]:
    """Read the system-wide Windows QPC clock used by external B7 observers."""

    if _QPC_COUNTER is None or _QPC_FREQUENCY is None:
        raise ProviderReplayDisabled("windows_qpc_unavailable")
    ticks = ctypes.c_longlong()
    frequency = ctypes.c_longlong()
    if not _QPC_COUNTER(ctypes.byref(ticks)):
        raise ProviderReplayDisabled("windows_qpc_counter_failed")
    if not _QPC_FREQUENCY(ctypes.byref(frequency)):
        raise ProviderReplayDisabled("windows_qpc_frequency_failed")
    if ticks.value <= 0 or frequency.value <= 0:
        raise ProviderReplayDisabled("windows_qpc_invalid")
    return int(ticks.value), int(frequency.value)


def provider_replay_fixture_text(provider: str) -> str:
    normalized = str(provider or "").strip().lower()
    try:
        return _PROVIDER_REPLAY_TEXT[normalized]
    except KeyError as exc:
        raise ValueError("unsupported provider replay provider") from exc


def provider_replay_fixture_sha256(provider: str) -> str:
    return hashlib.sha256(provider_replay_fixture_text(provider).encode("utf-8")).hexdigest()


def provider_replay_fixture_duration_ms_from_environment() -> int:
    """Return bounded, non-content metadata for the installed replay fixture."""

    raw = os.getenv(PROVIDER_REPLAY_FIXTURE_DURATION_MS_ENV, "").strip()
    if not raw:
        return PROVIDER_REPLAY_DEFAULT_FIXTURE_DURATION_MS
    try:
        duration_ms = int(raw)
    except ValueError:
        return PROVIDER_REPLAY_DEFAULT_FIXTURE_DURATION_MS
    if not 100 <= duration_ms <= PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS:
        return PROVIDER_REPLAY_DEFAULT_FIXTURE_DURATION_MS
    return duration_ms


def provider_replay_manual_stop_from_environment() -> bool:
    """Return the exact private manual-stop gate or reject an ambiguous value."""

    raw = os.getenv(PROVIDER_REPLAY_MANUAL_STOP_ENV, "").strip()
    if raw in {"", "0"}:
        return False
    if raw == "1":
        return True
    raise ProviderReplayDisabled("manual_stop_mode_invalid")


def provider_replay_post_processing_from_environment() -> bool:
    """Return the exact private cloud-polishing replay gate.

    This process-start-only switch deliberately cannot be selected through the
    HTTP control plane.  It therefore keeps the established raw ProviderReplay
    contract as the default and prevents an armed raw sample from turning into
    a billable cloud request.
    """

    raw = os.getenv(PROVIDER_REPLAY_POST_PROCESSING_ENV, "").strip()
    if raw in {"", "0"}:
        return False
    if raw == "1":
        return True
    raise ProviderReplayDisabled("post_processing_mode_invalid")


@dataclass
class _ProviderReplaySample:
    run_id: str
    sample_id: str
    provider: str
    state: str
    created_at_monotonic: float
    expires_at_monotonic: float
    session_id: str | None = None
    target_generation_sha256: str | None = None
    activation_kind: str | None = None
    markers: dict[str, dict[str, Any]] = field(default_factory=dict)
    capture_attestation: dict[str, Any] | None = None
    expected_audio_preparation_implementation: str | None = None
    actual_audio_preparation_implementation: str | None = None
    manual_stop_required: bool = False
    manual_stop_ready: bool = False
    manual_stop_ready_attestation: dict[str, Any] | None = None
    manual_stop_request: dict[str, Any] | None = None
    manual_stop_completed: bool = False
    error_code: str | None = None


@dataclass
class ProviderReplayExecution:
    """Private installed-runtime context passed through the real controller."""

    registry: ProviderReplayRegistry
    run_id: str
    sample_id: str
    provider: str
    injection_target_guard: Any
    expected_audio_preparation_implementation: str | None = None
    azure_raw_transport: Callable[..., Any] | None = None
    speechmatics_batch_raw_transport: Callable[..., Any] | None = None
    soniox_server: LocalSonioxReplayServer | None = None
    session_id: str | None = None
    manual_stop_required: bool = False
    post_processing_enabled: bool = False
    watchdog_task: asyncio.Task | None = None
    auto_stop_task: asyncio.Task | None = None
    authoritative_fixture_duration_ms: int = PROVIDER_REPLAY_DEFAULT_FIXTURE_DURATION_MS
    _closed: bool = False
    _pending_markers: list[tuple[str, int, int]] = field(default_factory=list)
    _pending_manual_stop_ready: tuple[int, int] | None = None
    _manual_stop_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def soniox_url(self) -> str | None:
        return self.soniox_server.url if self.soniox_server is not None else None

    @property
    def soniox_final_message_sha256(self) -> str | None:
        return self.soniox_server.final_message_sha256 if self.soniox_server is not None else None

    def bind_session(self, session_id: str) -> dict[str, Any]:
        result = self.registry.bind_session(
            run_id=self.run_id,
            sample_id=self.sample_id,
            session_id=session_id,
        )
        with self._manual_stop_lock:
            self.session_id = str(result["sessionId"])
            pending_ready, self._pending_manual_stop_ready = self._pending_manual_stop_ready, None
        pending, self._pending_markers = self._pending_markers, []
        for marker, qpc_ticks, qpc_frequency in pending:
            self.registry.record_marker(
                run_id=self.run_id,
                sample_id=self.sample_id,
                session_id=self.session_id,
                marker=marker,
                qpc_ticks=qpc_ticks,
                qpc_frequency=qpc_frequency,
            )
        if pending_ready is not None:
            self.registry.mark_manual_stop_ready(
                run_id=self.run_id,
                sample_id=self.sample_id,
                session_id=self.session_id,
                qpc_ticks=pending_ready[0],
                qpc_frequency=pending_ready[1],
            )
        return result

    def marker(
        self,
        marker: str,
        *,
        qpc_snapshot: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        if self.session_id is None:
            if any(name == marker for name, _ticks, _frequency in self._pending_markers):
                raise ProviderReplayConflict("provider replay marker already recorded")
            ticks, frequency = (
                qpc_snapshot if qpc_snapshot is not None else self.registry.capture_marker_timestamp(marker)
            )
            self._pending_markers.append((marker, int(ticks), int(frequency)))
            return {
                "marker": marker,
                "qpcTicks": int(ticks),
                "qpcFrequency": int(frequency),
            }
        return self.registry.record_marker(
            run_id=self.run_id,
            sample_id=self.sample_id,
            session_id=self.session_id,
            marker=marker,
            qpc_ticks=(qpc_snapshot[0] if qpc_snapshot is not None else None),
            qpc_frequency=(qpc_snapshot[1] if qpc_snapshot is not None else None),
        )

    def fail(self, error_code: str) -> dict[str, Any] | None:
        with contextlib.suppress(ProviderReplayError):
            return self.registry.fail(
                run_id=self.run_id,
                sample_id=self.sample_id,
                error_code=error_code,
            )
        return None

    def attach_capture_attestation(self, payload: dict[str, Any] | None) -> dict[str, Any]:
        if self.session_id is None:
            raise ProviderReplayConflict("provider replay capture attestation requires a bound session")
        return self.registry.record_capture_attestation(
            run_id=self.run_id,
            sample_id=self.sample_id,
            session_id=self.session_id,
            payload=payload,
        )

    def attach_audio_preparation_attestation(
        self,
        implementation: str,
    ) -> dict[str, Any]:
        if self.session_id is None:
            raise ProviderReplayConflict("provider replay audio preparation requires a bound session")
        return self.registry.record_audio_preparation_attestation(
            run_id=self.run_id,
            sample_id=self.sample_id,
            session_id=self.session_id,
            implementation=implementation,
        )

    def mark_manual_stop_ready(self) -> dict[str, Any]:
        if not self.manual_stop_required:
            raise ProviderReplayConflict("provider replay manual stop is not enabled")
        with self._manual_stop_lock:
            bound_session = self.session_id
            if bound_session is None:
                if self._pending_manual_stop_ready is not None:
                    raise ProviderReplayConflict("provider replay manual stop readiness already recorded")
                self._pending_manual_stop_ready = self.registry.capture_manual_stop_timestamp()
                pending_ready = self._pending_manual_stop_ready
            else:
                pending_ready = None
        if pending_ready is not None:
            return {
                "source": "rust_audio_frame_pipe_fixture_consumed",
                "qpcTicks": pending_ready[0],
                "qpcFrequency": pending_ready[1],
            }
        if bound_session is None:  # pragma: no cover - guarded by the lock branch above
            raise ProviderReplayConflict("provider replay manual stop session is unavailable")
        return self.registry.mark_manual_stop_ready(
            run_id=self.run_id,
            sample_id=self.sample_id,
            session_id=bound_session,
        )

    def attest_manual_stop_request(self, session_id: str) -> dict[str, Any]:
        if not self.manual_stop_required:
            raise ProviderReplayConflict("provider replay manual stop is not enabled")
        with self._manual_stop_lock:
            bound_session = self.session_id
        if bound_session is None or not hmac.compare_digest(bound_session, session_id):
            raise ProviderReplayConflict("provider replay manual stop session binding failed")
        return self.registry.record_manual_stop_request(
            run_id=self.run_id,
            sample_id=self.sample_id,
            session_id=session_id,
        )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        watchdog, self.watchdog_task = self.watchdog_task, None
        current = asyncio.current_task()
        if watchdog is not None and watchdog is not current and not watchdog.done():
            watchdog.cancel()
            await asyncio.gather(watchdog, return_exceptions=True)
        auto_stop, self.auto_stop_task = self.auto_stop_task, None
        if auto_stop is not None and auto_stop is not current and not auto_stop.done():
            auto_stop.cancel()
            await asyncio.gather(auto_stop, return_exceptions=True)
        if self.soniox_server is not None:
            await self.soniox_server.close()


class ProviderReplayRegistry:
    """Bounded, one-shot state for the installed-provider B7 harness.

    The registry contains no transcript payload and performs no provider work.
    It only owns the bounded one-shot state and QPC evidence binding used by the
    installed replay execution context.
    """

    def __init__(
        self,
        gate: ProviderReplayRuntimeGate,
        *,
        ttl_seconds: float = PROVIDER_REPLAY_DEFAULT_TTL_SECONDS,
        max_entries: int = PROVIDER_REPLAY_MAX_ENTRIES,
        monotonic: Callable[[], float] = time.monotonic,
        uuid_factory: Callable[[], UUID] = uuid4,
        qpc_clock: Callable[[], tuple[int, int]] = windows_qpc_snapshot,
        authoritative_fixture_duration_ms: int = (PROVIDER_REPLAY_DEFAULT_FIXTURE_DURATION_MS),
        manual_stop_enabled: bool = False,
        post_processing_enabled: bool = False,
    ) -> None:
        if ttl_seconds <= 0 or ttl_seconds > 1_200:
            raise ValueError("provider replay TTL must be in (0, 1200]")
        if max_entries < 1 or max_entries > 4096:
            raise ValueError("provider replay max_entries must be in [1, 4096]")
        self.gate = gate
        self._ttl_seconds = float(ttl_seconds)
        self._max_entries = int(max_entries)
        self._monotonic = monotonic
        self._uuid_factory = uuid_factory
        self._qpc_clock = qpc_clock
        duration_ms = int(authoritative_fixture_duration_ms)
        if not 100 <= duration_ms <= PROVIDER_REPLAY_MAX_FIXTURE_DURATION_MS:
            raise ValueError("provider replay fixture duration is out of bounds")
        self.authoritative_fixture_duration_ms = duration_ms
        self.manual_stop_enabled = bool(manual_stop_enabled)
        self.post_processing_enabled = bool(post_processing_enabled)
        self._samples: dict[str, _ProviderReplaySample] = {}
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.gate.enabled)

    def _require_enabled(self) -> tuple[str, str]:
        if not self.gate.enabled or self.gate.run_id is None or self.gate.process_generation_fingerprint is None:
            raise ProviderReplayDisabled("provider replay is not enabled")
        return self.gate.run_id, self.gate.process_generation_fingerprint

    def _canonical_matching_run(self, run_id: str) -> str:
        expected, _fingerprint = self._require_enabled()
        canonical = canonical_replay_uuid(run_id)
        if canonical is None or not hmac.compare_digest(canonical, expected):
            raise ProviderReplayNotFound("provider replay sample not found")
        return canonical

    def _expire_locked(self, now: float) -> None:
        for sample in self._samples.values():
            if (
                sample.state
                in {
                    "prepared",
                    "activation_armed",
                    "starting",
                    "armed",
                }
                and now >= sample.expires_at_monotonic
            ):
                sample.state = "expired"

    def _trim_locked(self) -> None:
        if len(self._samples) < self._max_entries:
            return
        terminal = sorted(
            (
                sample
                for sample in self._samples.values()
                if sample.state not in {"prepared", "activation_armed", "starting", "armed"}
            ),
            key=lambda item: item.created_at_monotonic,
        )
        while terminal and len(self._samples) >= self._max_entries:
            stale = terminal.pop(0)
            self._samples.pop(stale.sample_id, None)
        if len(self._samples) >= self._max_entries:
            raise ProviderReplayCapacityError("provider replay registry is full")

    def _sample_locked(
        self,
        *,
        run_id: str,
        sample_id: str,
        now: float,
    ) -> _ProviderReplaySample:
        canonical_run = self._canonical_matching_run(run_id)
        canonical_sample = canonical_replay_uuid(sample_id)
        sample = self._samples.get(canonical_sample or "")
        if sample is None or not hmac.compare_digest(sample.run_id, canonical_run) or sample.state == "expired":
            raise ProviderReplayNotFound("provider replay sample not found")
        if now >= sample.expires_at_monotonic:
            sample.state = "expired"
            raise ProviderReplayNotFound("provider replay sample not found")
        return sample

    def prepare(
        self,
        *,
        run_id: str,
        provider: str,
        expected_audio_preparation_implementation: str | None = None,
        manual_stop_required: bool = False,
    ) -> dict[str, Any]:
        canonical_run = self._canonical_matching_run(run_id)
        normalized_provider = str(provider or "").strip().lower()
        if normalized_provider not in PROVIDER_REPLAY_PROVIDERS:
            raise ValueError("unsupported provider replay provider")
        if bool(manual_stop_required) is not self.manual_stop_enabled:
            raise ProviderReplayConflict("provider replay manual stop gate mismatch")
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            if any(
                sample.state in {"prepared", "activation_armed", "starting", "armed"}
                for sample in self._samples.values()
            ):
                raise ProviderReplayConflict("another provider replay sample is active")
            self._trim_locked()
            sample_id = canonical_replay_uuid(str(self._uuid_factory()))
            if sample_id is None or sample_id in self._samples:
                raise ProviderReplayConflict("provider replay sample id collision")
            sample = _ProviderReplaySample(
                run_id=canonical_run,
                sample_id=sample_id,
                provider=normalized_provider,
                state="prepared",
                created_at_monotonic=now,
                expires_at_monotonic=now + self._ttl_seconds,
                expected_audio_preparation_implementation=(
                    str(expected_audio_preparation_implementation or "").strip() or None
                ),
                manual_stop_required=self.manual_stop_enabled,
            )
            self._samples[sample_id] = sample
            return self._public_locked(sample, now=now)

    def status(self, *, run_id: str, sample_id: str) -> dict[str, Any]:
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            return self._public_locked(sample, now=now)

    def arm_unsupported(
        self,
        *,
        run_id: str,
        sample_id: str,
        target_process_id: int,
        target_creation_time_100ns: int,
    ) -> dict[str, Any]:
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if sample.state != "prepared":
                raise ProviderReplayConflict("provider replay sample is not prepared")
            target_material = (f"provider-replay-target-v1\0{target_process_id}\0{target_creation_time_100ns}").encode(
                "ascii"
            )
            sample.target_generation_sha256 = hashlib.sha256(target_material).hexdigest()
            sample.state = "unsupported"
            return self._public_locked(sample, now=now)

    def begin_arm(
        self,
        *,
        run_id: str,
        sample_id: str,
        target_process_id: int,
        target_creation_time_100ns: int,
        activation_kind: str,
    ) -> dict[str, Any]:
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if sample.state != "prepared":
                raise ProviderReplayConflict("provider replay sample is not prepared")
            normalized_activation = str(activation_kind or "").strip().lower()
            if normalized_activation not in {"hotkey", "button"}:
                raise ProviderReplayConflict("provider replay activation kind is invalid")
            target_material = (f"provider-replay-target-v1\0{target_process_id}\0{target_creation_time_100ns}").encode(
                "ascii"
            )
            sample.target_generation_sha256 = hashlib.sha256(target_material).hexdigest()
            sample.activation_kind = normalized_activation
            sample.state = "activation_armed"
            return self._public_locked(sample, now=now)

    def claim_activation(
        self,
        *,
        run_id: str,
        sample_id: str,
        activation_kind: str,
    ) -> dict[str, Any]:
        """Consume one native activation for an explicitly armed sample.

        The state transition is the at-most-once fence between the shell's
        native QPC marker and construction of a billable-capable pipeline. A
        duplicate or mismatched activation therefore cannot start a second
        provider execution.
        """

        normalized_activation = str(activation_kind or "").strip().lower()
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if sample.state != "activation_armed" or sample.activation_kind != normalized_activation:
                raise ProviderReplayConflict("provider replay activation binding failed")
            sample.state = "starting"
            return self._public_locked(sample, now=now)

    def bind_session(
        self,
        *,
        run_id: str,
        sample_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Internal future provider hook; never exposed by the Phase 1 arm route."""

        canonical_session = canonical_replay_uuid(session_id)
        if canonical_session is None:
            raise ProviderReplayConflict("provider replay session id is invalid")
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            # Accepting ``prepared`` here keeps the internal marker unit helper
            # usable without a Windows target. The HTTP execution path always
            # calls begin_arm first and therefore binds only from ``starting``.
            if sample.state not in {"prepared", "starting"} or sample.session_id is not None:
                raise ProviderReplayConflict("provider replay sample is not bindable")
            sample.session_id = canonical_session
            sample.state = "armed"
            return self._public_locked(sample, now=now)

    def fail(
        self,
        *,
        run_id: str,
        sample_id: str,
        error_code: str,
    ) -> dict[str, Any]:
        normalized_error = str(error_code or "").strip().lower()
        if normalized_error not in _PROVIDER_REPLAY_ERROR_CODES:
            normalized_error = "arm_failed"
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if sample.state in {"completed", "failed", "unsupported"}:
                return self._public_locked(sample, now=now)
            sample.state = "failed"
            sample.error_code = normalized_error
            return self._public_locked(sample, now=now)

    def mark_manual_stop_ready(
        self,
        *,
        run_id: str,
        sample_id: str,
        session_id: str,
        qpc_ticks: int | None = None,
        qpc_frequency: int | None = None,
    ) -> dict[str, Any]:
        """Attest that the exact replay fixture reached its reader boundary."""

        canonical_session = canonical_replay_uuid(session_id)
        if canonical_session is None:
            raise ProviderReplayConflict("provider replay session id is invalid")
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if (
                not self.manual_stop_enabled
                or not sample.manual_stop_required
                or sample.state != "armed"
                or sample.session_id is None
                or not hmac.compare_digest(sample.session_id, canonical_session)
            ):
                raise ProviderReplayConflict("provider replay manual stop readiness binding failed")
            if sample.manual_stop_ready_attestation is not None:
                raise ProviderReplayConflict("provider replay manual stop readiness already recorded")
            ticks, frequency = self._manual_stop_timestamp(
                qpc_ticks=qpc_ticks,
                qpc_frequency=qpc_frequency,
            )
            artifact = {
                "contractVersion": PROVIDER_REPLAY_CONTRACT_VERSION,
                "source": "rust_audio_frame_pipe_fixture_consumed",
                "runId": sample.run_id,
                "sampleId": sample.sample_id,
                "sessionId": sample.session_id,
                "processGenerationFingerprint": (self.gate.process_generation_fingerprint),
                "qpcTicks": ticks,
                "qpcFrequency": frequency,
            }
            sample.manual_stop_ready = True
            sample.manual_stop_ready_attestation = artifact
            return dict(artifact)

    def record_manual_stop_request(
        self,
        *,
        run_id: str,
        sample_id: str,
        session_id: str,
        qpc_ticks: int | None = None,
        qpc_frequency: int | None = None,
    ) -> dict[str, Any]:
        """Bind the visible frontend Stop request to one ready replay sample."""

        canonical_session = canonical_replay_uuid(session_id)
        if canonical_session is None:
            raise ProviderReplayConflict("provider replay session id is invalid")
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if (
                not self.manual_stop_enabled
                or not sample.manual_stop_required
                or not sample.manual_stop_ready
                or sample.state != "armed"
                or sample.session_id is None
                or not hmac.compare_digest(sample.session_id, canonical_session)
            ):
                raise ProviderReplayConflict("provider replay manual stop request binding failed")
            if sample.manual_stop_request is not None:
                raise ProviderReplayConflict("provider replay manual stop request already recorded")
            ticks, frequency = self._manual_stop_timestamp(
                qpc_ticks=qpc_ticks,
                qpc_frequency=qpc_frequency,
            )
            artifact = {
                "contractVersion": PROVIDER_REPLAY_CONTRACT_VERSION,
                "source": "uia_stop_request",
                "runId": sample.run_id,
                "sampleId": sample.sample_id,
                "sessionId": sample.session_id,
                "processGenerationFingerprint": (self.gate.process_generation_fingerprint),
                "qpcTicks": ticks,
                "qpcFrequency": frequency,
            }
            sample.manual_stop_request = artifact
            return dict(artifact)

    def record_marker(
        self,
        *,
        run_id: str,
        sample_id: str,
        session_id: str,
        marker: str,
        qpc_ticks: int | None = None,
        qpc_frequency: int | None = None,
    ) -> dict[str, Any]:
        source = _MARKER_SOURCES.get(marker)
        if source is None:
            raise ProviderReplayConflict("provider replay marker is not allowed")
        canonical_session = canonical_replay_uuid(session_id)
        if canonical_session is None:
            raise ProviderReplayConflict("provider replay session id is invalid")
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if (
                sample.state != "armed"
                or sample.session_id is None
                or not hmac.compare_digest(sample.session_id, canonical_session)
            ):
                raise ProviderReplayConflict("provider replay session binding failed")
            if marker in sample.markers:
                raise ProviderReplayConflict("provider replay marker already recorded")
            if (qpc_ticks is None) != (qpc_frequency is None):
                raise ProviderReplayDisabled("windows_qpc_invalid")
            if qpc_ticks is None:
                ticks, frequency = self._qpc_clock()
            else:
                if qpc_frequency is None:
                    raise ProviderReplayDisabled("windows_qpc_invalid")
                ticks, frequency = int(qpc_ticks), int(qpc_frequency)
            if ticks <= 0 or frequency <= 0:
                raise ProviderReplayDisabled("windows_qpc_invalid")
            artifact = {
                "ok": True,
                "apiVersion": PROVIDER_REPLAY_CONTRACT_VERSION,
                "runId": sample.run_id,
                "sampleId": sample.sample_id,
                "sessionId": sample.session_id,
                "processGenerationFingerprint": (self.gate.process_generation_fingerprint),
                "source": source,
                "marker": marker,
                "qpcTicks": int(ticks),
                "qpcFrequency": int(frequency),
            }
            sample.markers[marker] = artifact
            if marker == "session_finished_emitted":
                if sample.manual_stop_required and sample.manual_stop_request is None:
                    sample.state = "failed"
                    sample.error_code = "manual_stop_missing"
                else:
                    sample.manual_stop_completed = sample.manual_stop_required
                    sample.state = "completed"
            return dict(artifact)

    def record_capture_attestation(
        self,
        *,
        run_id: str,
        sample_id: str,
        session_id: str,
        payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Bind private frame-reader evidence to one armed replay sample."""

        if not isinstance(payload, dict):
            raise ProviderReplayConflict("provider replay capture attestation is unavailable")
        canonical_session = canonical_replay_uuid(session_id)
        if canonical_session is None:
            raise ProviderReplayConflict("provider replay session id is invalid")
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if (
                sample.state != "armed"
                or sample.session_id is None
                or not hmac.compare_digest(sample.session_id, canonical_session)
            ):
                raise ProviderReplayConflict("provider replay capture attestation binding failed")
            if sample.capture_attestation is not None:
                raise ProviderReplayConflict("provider replay capture attestation already recorded")
            artifact: dict[str, Any] = {
                "contractVersion": PROVIDER_REPLAY_CONTRACT_VERSION,
                "source": "rust_audio_frame_pipe_reader",
                "runId": sample.run_id,
                "sampleId": sample.sample_id,
                "sessionId": sample.session_id,
                "processGenerationFingerprint": (self.gate.process_generation_fingerprint),
            }
            # Copy only the bounded reader contract. In particular, a fixture
            # path or any arbitrary diagnostic context can never escape through
            # this status endpoint.
            artifact.update({field_name: payload.get(field_name) for field_name in _CAPTURE_ATTESTATION_READER_FIELDS})
            sample.capture_attestation = artifact
            return dict(artifact)

    def record_audio_preparation_attestation(
        self,
        *,
        run_id: str,
        sample_id: str,
        session_id: str,
        implementation: str,
    ) -> dict[str, Any]:
        canonical_session = canonical_replay_uuid(session_id)
        if canonical_session is None:
            raise ProviderReplayConflict("provider replay session id is invalid")
        actual = str(implementation or "").strip()
        now = self._monotonic()
        with self._lock:
            self._expire_locked(now)
            sample = self._sample_locked(
                run_id=run_id,
                sample_id=sample_id,
                now=now,
            )
            if (
                sample.state != "armed"
                or sample.session_id is None
                or not hmac.compare_digest(sample.session_id, canonical_session)
            ):
                raise ProviderReplayConflict("provider replay audio preparation binding failed")
            if sample.actual_audio_preparation_implementation is not None:
                raise ProviderReplayConflict("provider replay audio preparation already recorded")
            if (
                not actual
                or sample.expected_audio_preparation_implementation is None
                or actual != sample.expected_audio_preparation_implementation
            ):
                raise ProviderReplayConflict("provider replay audio preparation mismatch")
            sample.actual_audio_preparation_implementation = actual
            return {
                "expected": sample.expected_audio_preparation_implementation,
                "actual": actual,
            }

    def capture_marker_timestamp(self, marker: str) -> tuple[int, int]:
        """Capture an allowlisted QPC boundary before a session id exists."""

        if marker not in _MARKER_SOURCES:
            raise ProviderReplayConflict("provider replay marker is not allowed")
        ticks, frequency = self._qpc_clock()
        if ticks <= 0 or frequency <= 0:
            raise ProviderReplayDisabled("windows_qpc_invalid")
        return int(ticks), int(frequency)

    def capture_manual_stop_timestamp(self) -> tuple[int, int]:
        return self._manual_stop_timestamp()

    def _manual_stop_timestamp(
        self,
        *,
        qpc_ticks: int | None = None,
        qpc_frequency: int | None = None,
    ) -> tuple[int, int]:
        if (qpc_ticks is None) != (qpc_frequency is None):
            raise ProviderReplayDisabled("windows_qpc_invalid")
        if qpc_ticks is None:
            ticks, frequency = self._qpc_clock()
        else:
            if qpc_frequency is None:
                raise ProviderReplayDisabled("windows_qpc_invalid")
            ticks, frequency = int(qpc_ticks), int(qpc_frequency)
        if ticks <= 0 or frequency <= 0:
            raise ProviderReplayDisabled("windows_qpc_invalid")
        return int(ticks), int(frequency)

    def _public_locked(
        self,
        sample: _ProviderReplaySample,
        *,
        now: float,
    ) -> dict[str, Any]:
        _run_id, fingerprint = self._require_enabled()
        return {
            "contractVersion": PROVIDER_REPLAY_CONTRACT_VERSION,
            "runId": sample.run_id,
            "sampleId": sample.sample_id,
            "provider": sample.provider,
            "fixtureText": provider_replay_fixture_text(sample.provider),
            "fixtureTextSha256": provider_replay_fixture_sha256(sample.provider),
            "fixtureTextLength": len(provider_replay_fixture_text(sample.provider)),
            "authoritativeFixtureDurationMs": (self.authoritative_fixture_duration_ms),
            "state": sample.state,
            "expiresInMs": max(
                0,
                round((sample.expires_at_monotonic - now) * 1000),
            ),
            "sessionId": sample.session_id,
            "processGenerationFingerprint": fingerprint,
            "targetGenerationSha256": sample.target_generation_sha256,
            "activationKind": sample.activation_kind,
            "errorCode": sample.error_code,
            "captureAttestation": (
                dict(sample.capture_attestation) if sample.capture_attestation is not None else None
            ),
            "audioPreparationImplementationExpected": (sample.expected_audio_preparation_implementation),
            "audioPreparationImplementationActual": (sample.actual_audio_preparation_implementation),
            "manualStopRequired": sample.manual_stop_required,
            "postProcessingMode": "cloud" if self.post_processing_enabled else "raw",
            "manualStopReady": sample.manual_stop_ready,
            "manualStopReadyAttestation": (
                dict(sample.manual_stop_ready_attestation) if sample.manual_stop_ready_attestation is not None else None
            ),
            "manualStopRequested": sample.manual_stop_request is not None,
            "manualStopCompleted": sample.manual_stop_completed,
            "manualStopRequest": (dict(sample.manual_stop_request) if sample.manual_stop_request is not None else None),
            "markers": [dict(item) for item in sample.markers.values()],
        }
