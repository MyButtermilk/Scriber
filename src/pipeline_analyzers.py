"""Local VAD / Smart Turn analyzer cache and microphone device resolution helpers."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import re
import sys
import threading
from threading import Thread as _RealThread, Timer as _RealTimer
from typing import Any

from loguru import logger
from pipecat.processors.frame_processor import FrameProcessor
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
from pipecat.turns.user_turn_processor import UserTurnProcessor
from pipecat.turns.user_turn_strategies import UserTurnStrategies

from src.audio_devices import resolve_input_microphone_device
from src.config import Config
from src.core.provider_capabilities import get_capabilities
from src.device_monitor import get_device_guard_lock
from src.runtime.env_values import env_float
from src.runtime.smart_turn_mel import install_smart_turn_mel_acceleration
from src.runtime.task_supervisor import AsyncTaskSupervisor

# Prevent OpenBLAS/OMP from spawning 16-24 idle worker threads when Silero VAD
# or SmartTurn runs tiny 512-sample frames on high-core-count Windows CPUs.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

_SHARED_SILERO_LOCK = threading.Lock()
_SHARED_SILERO_SESSIONS: dict[str, Any] = {}
_SHARED_SILERO_INSTALLED = False


def _install_shared_silero_onnx_session() -> None:
    """Share one immutable, non-spinning ONNX Runtime InferenceSession across Silero VAD instances.

    Pipecat's SileroOnnxModel creates a brand-new onnxruntime.InferenceSession
    (~5 MB native C++ arena, 70-240 ms load time) for every recording session.
    InferenceSession.run() is stateless and thread-safe while each SileroOnnxModel
    keeps its own isolated recurrent ``_state`` and ``_context`` buffers.
    Sharing the immutable session eliminates both the per-dictation reload stall
    and the +100 MB C++ arena pileup across repeated dictations.
    """
    global _SHARED_SILERO_INSTALLED
    if _SHARED_SILERO_INSTALLED:
        return
    with _SHARED_SILERO_LOCK:
        if _SHARED_SILERO_INSTALLED:
            return
        try:
            from src.runtime.onnx_import import load_onnxruntime

            onnxruntime = load_onnxruntime()
            from pipecat.audio.vad.silero import SileroOnnxModel
        except Exception:
            return
        if getattr(SileroOnnxModel.__init__, "_scriber_shared_ort", False):
            _SHARED_SILERO_INSTALLED = True
            return

        def _shared_init(self, path, force_onnx_cpu=True):
            cache_key = f"{path}|{bool(force_onnx_cpu)}"
            with _SHARED_SILERO_LOCK:
                session = _SHARED_SILERO_SESSIONS.get(cache_key)
                if session is None:
                    opts = onnxruntime.SessionOptions()
                    opts.inter_op_num_threads = 1
                    opts.intra_op_num_threads = 1
                    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
                    opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
                    if force_onnx_cpu and "CPUExecutionProvider" in onnxruntime.get_available_providers():
                        session = onnxruntime.InferenceSession(
                            path, providers=["CPUExecutionProvider"], sess_options=opts
                        )
                    else:
                        session = onnxruntime.InferenceSession(path, sess_options=opts)
                    _SHARED_SILERO_SESSIONS[cache_key] = session
            self.session = session
            self.reset_states()
            self.sample_rates = [8000, 16000]

        _shared_init._scriber_shared_ort = True  # type: ignore[attr-defined]
        SileroOnnxModel.__init__ = _shared_init  # type: ignore[method-assign]
        _SHARED_SILERO_INSTALLED = True


def _optimize_silero_vad_instance(vad_analyzer: Any) -> Any:
    """Run real Pipecat Silero VAD inline on the event loop instead of hopping a ThreadPoolExecutor 31x/sec.

    One 512-sample Silero window takes ~0.25 ms on CPU (< 0.8% of a 32 ms audio
    frame). Dispatching every 32 ms frame through a per-session ThreadPoolExecutor
    burns ~6% of a CPU core in Windows IOCP loopback wakeups and leaks a worker
    thread until GC. Running ``_run_analyzer`` inline cuts VAD live CPU by ~5x.
    """
    if vad_analyzer is None:
        return None
    if type(vad_analyzer).__module__ != "pipecat.audio.vad.silero":
        return vad_analyzer
    run_analyzer = getattr(vad_analyzer, "_run_analyzer", None)
    if not callable(run_analyzer):
        return vad_analyzer
    executor = getattr(vad_analyzer, "_executor", None)
    if executor is not None and callable(getattr(executor, "shutdown", None)):
        with contextlib.suppress(Exception):
            executor.shutdown(wait=False)

    async def _inline_analyze_audio(buffer: bytes):
        return run_analyzer(buffer)

    vad_analyzer.analyze_audio = _inline_analyze_audio
    return vad_analyzer


def _pl() -> Any:
    return sys.modules["src.pipeline"]


def _silero_vad_available() -> bool:
    pipeline_mod = _pl()
    if not pipeline_mod.HAS_SILERO_VAD:
        return False
    mod_dict = vars(pipeline_mod)
    if "SileroVADAnalyzer" in mod_dict:
        return mod_dict["SileroVADAnalyzer"] is not None
    return True


def _smart_turn_available() -> bool:
    pipeline_mod = _pl()
    if not pipeline_mod.HAS_SMART_TURN:
        return False
    mod_dict = vars(pipeline_mod)
    if "LocalSmartTurnAnalyzerV3" in mod_dict:
        return mod_dict["LocalSmartTurnAnalyzerV3"] is not None
    return True


def _resolve_silero_vad_class() -> Any | None:
    pipeline_mod = _pl()
    if not pipeline_mod.HAS_SILERO_VAD:
        return None
    mod_dict = vars(pipeline_mod)
    if "SileroVADAnalyzer" in mod_dict:
        return mod_dict["SileroVADAnalyzer"]
    loader = getattr(pipeline_mod, "_load_silero_vad_analyzer", None)
    return loader() if callable(loader) else getattr(pipeline_mod, "SileroVADAnalyzer", None)


def _resolve_local_smart_turn_class() -> Any | None:
    pipeline_mod = _pl()
    if not pipeline_mod.HAS_SMART_TURN:
        return None
    mod_dict = vars(pipeline_mod)
    if "LocalSmartTurnAnalyzerV3" in mod_dict:
        return mod_dict["LocalSmartTurnAnalyzerV3"]
    loader = getattr(pipeline_mod, "_load_local_smart_turn_analyzer", None)
    return loader() if callable(loader) else getattr(pipeline_mod, "LocalSmartTurnAnalyzerV3", None)


def _create_local_smart_turn_analyzer(**kwargs: Any) -> Any:
    """Create SmartTurn with Scriber's compact-NumPy matrix acceleration."""

    analyzer_cls = _resolve_local_smart_turn_class()
    if analyzer_cls is None:
        raise RuntimeError("LocalSmartTurnAnalyzerV3 is unavailable")
    try:
        install_smart_turn_mel_acceleration()
    except Exception as exc:
        # The no-BLAS fallback remains functionally correct if the tiny model
        # cannot be loaded. Release gates require the accelerated path.
        logger.warning(
            "SmartTurn mel acceleration unavailable; using NumPy fallback: {}",
            type(exc).__name__,
        )
    return analyzer_cls(**kwargs)


try:
    from pipecat.audio.vad.vad_analyzer import VADParams
except Exception:
    VADParams = None


class _AnalyzerCache:
    """Thread-safe, one-shot warmup pool for expensive analyzer instances.

    Pipecat analyzers contain mutable audio buffers, recurrent model state, and
    per-session executors. A processor cleans its analyzer at pipeline teardown,
    so returning that same instance to a later recording is unsafe. Startup may
    pre-create one unused instance of each analyzer; ``acquire_*`` atomically
    removes it from the pool and ownership transfers permanently to that
    recording. Later recordings receive newly constructed instances.
    """

    _lock = threading.Lock()
    _vad_analyzer = None
    _smart_turn_analyzer = None
    _refill_in_progress = False
    _vad_generation = 0
    _smart_turn_generation = 0
    _idle_eviction_timer: threading.Timer | None = None
    _cleanup_task_supervisor = AsyncTaskSupervisor(owner="analyzer cache")

    @classmethod
    def _idle_ttl_seconds(cls) -> float:
        raw = str(os.getenv("SCRIBER_ANALYZER_CACHE_TTL_SECONDS", "90")).strip()
        try:
            value = float(raw)
        except ValueError:
            return 90.0
        return max(0.0, value)

    @classmethod
    def _arm_idle_eviction_locked(cls) -> None:
        if cls._idle_eviction_timer is not None:
            cls._idle_eviction_timer.cancel()
            cls._idle_eviction_timer = None
        if cls._vad_analyzer is None and cls._smart_turn_analyzer is None:
            return
        ttl = cls._idle_ttl_seconds()
        if ttl <= 0.0 or _pl().threading.Thread is not _RealThread:
            return
        vad_gen = cls._vad_generation
        st_gen = cls._smart_turn_generation

        def _evict_if_unclaimed() -> None:
            with cls._lock:
                cls._idle_eviction_timer = None
                vad_to_clean = None
                st_to_clean = None
                if cls._vad_analyzer is not None and cls._vad_generation == vad_gen:
                    vad_to_clean = cls._vad_analyzer
                    cls._vad_analyzer = None
                    cls._vad_generation += 1
                if cls._smart_turn_analyzer is not None and cls._smart_turn_generation == st_gen:
                    st_to_clean = cls._smart_turn_analyzer
                    cls._smart_turn_analyzer = None
                    cls._smart_turn_generation += 1
            if vad_to_clean is not None or st_to_clean is not None:
                logger.debug("Evicting unclaimed analyzer cache after idle TTL")
                cls._cleanup_unclaimed(vad_to_clean, label="Silero VAD")
                cls._cleanup_unclaimed(st_to_clean, label="SmartTurn")

        timer = _RealTimer(ttl, _evict_if_unclaimed)
        timer.daemon = True
        timer.start()
        cls._idle_eviction_timer = timer

    @classmethod
    def _cancel_idle_eviction_locked(cls) -> None:
        if cls._idle_eviction_timer is not None:
            cls._idle_eviction_timer.cancel()
            cls._idle_eviction_timer = None

    @staticmethod
    def _cleanup_unclaimed(analyzer: Any, *, label: str) -> None:
        """Best-effort cleanup for a constructed analyzer that lost its slot."""

        if analyzer is None:
            return
        cleanup = getattr(analyzer, "cleanup", None)
        if not callable(cleanup):
            return
        try:
            cleanup_result = cleanup()
            if inspect.isawaitable(cleanup_result):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(cleanup_result)
                else:
                    _AnalyzerCache._cleanup_task_supervisor.spawn(
                        cleanup_result,
                        name=f"analyzer_cleanup_{label}",
                    )
        except Exception as exc:
            logger.debug(f"Unused {label} analyzer cleanup failed: {exc}")

    @classmethod
    async def drain_pending_cleanup_tasks(
        cls,
        *,
        timeout_seconds: float,
        cancel: bool = False,
    ) -> int:
        """Bound shutdown waiting for async cleanup of discarded analyzers."""

        return await cls._cleanup_task_supervisor.drain(
            timeout_seconds=timeout_seconds,
            cancel=cancel,
        )

    @classmethod
    def prewarm(
        cls,
        *,
        include_vad: bool = True,
        include_smart_turn: bool = True,
    ) -> None:
        """Create at most one requested, unclaimed analyzer of each type."""
        with cls._lock:
            vad_generation = cls._vad_generation
            smart_turn_generation = cls._smart_turn_generation
            needs_vad = bool(include_vad and _silero_vad_available() and cls._vad_analyzer is None)
            needs_smart_turn = bool(include_smart_turn and _smart_turn_available() and cls._smart_turn_analyzer is None)

        # Model construction stays outside the lock. A hotkey arriving during
        # background refill creates its own session instance instead of waiting
        # hundreds of milliseconds for the warm slot.
        vad_analyzer = None
        smart_turn_analyzer = None
        if needs_vad:
            vad_cls = _resolve_silero_vad_class()
            if vad_cls is not None:
                logger.info("Prewarming one-shot Silero VAD analyzer")
                _install_shared_silero_onnx_session()
                vad_analyzer = vad_cls()
        if needs_smart_turn and _resolve_local_smart_turn_class() is not None:
            logger.info("Prewarming one-shot SmartTurn V3 analyzer")
            smart_turn_analyzer = _create_local_smart_turn_analyzer()

        unused_vad = None
        unused_smart_turn = None
        with cls._lock:
            if (
                vad_analyzer is not None
                and cls._vad_analyzer is None
                and cls._vad_generation == vad_generation
                and bool(Config.SEGMENT_SPEECH_WITH_VAD or Config.MIC_AUTO_STOP_ENABLED)
            ):
                cls._vad_analyzer = vad_analyzer
            else:
                unused_vad = vad_analyzer
            if (
                smart_turn_analyzer is not None
                and cls._smart_turn_analyzer is None
                and cls._smart_turn_generation == smart_turn_generation
                and bool(Config.SEGMENT_SPEECH_WITH_VAD)
            ):
                cls._smart_turn_analyzer = smart_turn_analyzer
            else:
                unused_smart_turn = smart_turn_analyzer
            cls._arm_idle_eviction_locked()
        cls._cleanup_unclaimed(unused_vad, label="Silero VAD")
        cls._cleanup_unclaimed(unused_smart_turn, label="SmartTurn")

    @classmethod
    def request_background_replenish(
        cls,
        *,
        include_vad: bool = True,
        include_smart_turn: bool = True,
    ) -> bool:
        """Refill empty warm slots on a daemon thread after session teardown."""
        with cls._lock:
            needs_vad = bool(include_vad and _silero_vad_available() and cls._vad_analyzer is None)
            needs_smart_turn = bool(include_smart_turn and _smart_turn_available() and cls._smart_turn_analyzer is None)
            if cls._refill_in_progress or not (needs_vad or needs_smart_turn):
                return False
            cls._refill_in_progress = True

        def refill() -> None:
            try:
                cls.prewarm(
                    include_vad=include_vad,
                    include_smart_turn=include_smart_turn,
                )
            except Exception as exc:
                logger.debug(f"Analyzer warmup refill failed: {exc}")
            finally:
                with cls._lock:
                    cls._refill_in_progress = False

        try:
            _pl().threading.Thread(
                target=refill,
                name="scriber-analyzer-warmup",
                daemon=True,
            ).start()
        except Exception as exc:
            with cls._lock:
                cls._refill_in_progress = False
            logger.debug(f"Could not schedule analyzer warmup refill: {exc}")
            return False
        return True

    @classmethod
    def acquire_vad_analyzer(cls):
        """Claim a prewarmed Silero analyzer or create a fresh session instance."""
        vad_cls = _resolve_silero_vad_class()
        if vad_cls is None:
            return None
        with cls._lock:
            analyzer = cls._vad_analyzer
            cls._vad_analyzer = None
            if cls._smart_turn_analyzer is None:
                cls._cancel_idle_eviction_locked()
        if analyzer is not None:
            logger.debug("Claimed prewarmed Silero VAD analyzer for one recording")
            return analyzer
        logger.info("Initializing per-session Silero VAD analyzer")
        _install_shared_silero_onnx_session()
        return vad_cls()

    @classmethod
    def acquire_smart_turn_analyzer(cls):
        """Claim a prewarmed SmartTurn analyzer or create a fresh session instance."""
        if _resolve_local_smart_turn_class() is None:
            return None
        with cls._lock:
            analyzer = cls._smart_turn_analyzer
            cls._smart_turn_analyzer = None
            if cls._vad_analyzer is None:
                cls._cancel_idle_eviction_locked()
        if analyzer is not None:
            logger.debug("Claimed prewarmed SmartTurn V3 analyzer for one recording")
            return analyzer
        logger.info("Initializing per-session SmartTurn V3 analyzer")
        return _create_local_smart_turn_analyzer()

    @classmethod
    def clear_cache(cls):
        """Discard only unclaimed warmup instances."""
        with cls._lock:
            vad_analyzer = cls._vad_analyzer
            smart_turn_analyzer = cls._smart_turn_analyzer
            cls._vad_analyzer = None
            cls._smart_turn_analyzer = None
            cls._vad_generation += 1
            cls._smart_turn_generation += 1
            cls._cancel_idle_eviction_locked()
            logger.debug("Unclaimed analyzer warmup cache cleared")
        cls._cleanup_unclaimed(vad_analyzer, label="Silero VAD")
        cls._cleanup_unclaimed(smart_turn_analyzer, label="SmartTurn")

    @classmethod
    def discard_vad_cache(cls) -> None:
        """Release an unused Silero warmup when the user disables VAD."""
        with cls._lock:
            vad_analyzer = cls._vad_analyzer
            cls._vad_analyzer = None
            # Invalidate a constructor that is currently running outside the
            # lock. Even if the setting is re-enabled before it returns, that
            # stale generation must not repopulate the discarded warm slot.
            cls._vad_generation += 1
        logger.debug("Unclaimed Silero VAD warmup cache cleared")
        cls._cleanup_unclaimed(vad_analyzer, label="Silero VAD")


def _live_service_uses_async_finalization(service_name: str) -> bool:
    normalized = str(service_name or "")
    return normalized in {
        "groq",
        "mistral",
        "soniox_async",
        "mistral_async",
        "smallest_async",
        "deepgram_async",
        "gladia_async",
        "gemini_stt",
        "openai_async",
        "openrouter_stt",
        "speechmatics_async",
        "modulate_async",
        "meta_stt_async",
        "azure_mai",
        "assemblyai",
    } or (normalized == "soniox" and Config.SONIOX_MODE == "async")


def _live_service_needs_local_vad(service_name: str) -> bool:
    normalized = str(service_name or "")
    return normalized in {"openai", "deepgram", "gladia", "elevenlabs"} or _live_service_uses_async_finalization(
        normalized
    )


def _live_service_uses_native_streaming(service_name: str) -> bool:
    """Whether the active Live Mic route is a provider-native stream."""

    normalized = str(service_name or "").strip().lower()
    if normalized == "soniox" and Config.SONIOX_MODE == "async":
        return False
    return bool(get_capabilities(normalized).supports_live_streaming)


LIVE_STT_STOP_VAD_FLUSH_BEFORE_END = "vad_flush_before_end"
LIVE_STT_STOP_END_FRAME_FINALIZES = "end_frame_finalizes"
LIVE_STT_STOP_PROVIDER_MANUAL = "provider_manual"


def _live_stt_stop_strategy(
    service_name: str,
    *,
    segmented_service: bool = False,
) -> str:
    """Describe how one live STT service produces its final result on stop."""
    normalized = str(service_name or "")
    if segmented_service or normalized in {"openai", "deepgram", "elevenlabs"}:
        return LIVE_STT_STOP_VAD_FLUSH_BEFORE_END
    if normalized == "soniox" and Config.SONIOX_MODE == "realtime":
        return LIVE_STT_STOP_PROVIDER_MANUAL
    return LIVE_STT_STOP_END_FRAME_FINALIZES


def _live_analyzer_requirements(
    service_name: str,
    *,
    segmented_service: bool = False,
    provider_replay: bool = False,
) -> tuple[bool, bool]:
    """Return ``(needs_vad, uses_smart_turn)`` for one Live Mic session."""
    # Provider-native realtime transports own their streaming/session
    # boundaries.  A persisted segmentation preference must never attach
    # Silero to them and turn short local pauses into premature provider
    # commits. The flag remains available for segmented and async routes where
    # it deliberately creates upload boundaries.
    if _live_service_uses_native_streaming(service_name):
        return False, False

    vad_enabled = bool(Config.SEGMENT_SPEECH_WITH_VAD)
    uses_smart_turn = False
    needs_vad = bool(vad_enabled and (segmented_service or _live_service_needs_local_vad(service_name)))
    return needs_vad, uses_smart_turn


def _live_recording_gate_needed(
    service_name: str,
    *,
    segmented_service: bool,
    vad_attached: bool,
) -> bool:
    """Preserve one provider turn when no local VAD processor is attached."""
    return bool(segmented_service or (not vad_attached and _live_service_needs_local_vad(service_name)))


def _live_analyzer_diagnostics(
    *,
    vad_processor: Any,
    segmented_gate: Any,
    segmented_provider: bool,
    native_realtime_provider: bool,
    stop_strategy: str,
    smart_turn_processor: Any,
) -> dict[str, Any]:
    """Return explicit, structured analyzer state for support diagnostics."""
    return {
        "sileroVadSettingEnabled": bool(Config.SEGMENT_SPEECH_WITH_VAD),
        "sileroVadAvailable": _silero_vad_available(),
        "sileroVadAttached": vad_processor is not None,
        "sileroVadEffectiveEnabled": bool(Config.SEGMENT_SPEECH_WITH_VAD and not native_realtime_provider),
        "sileroSuppressedForNativeRealtime": bool(Config.SEGMENT_SPEECH_WITH_VAD and native_realtime_provider),
        "recordingGateAttached": segmented_gate is not None,
        "syntheticRecordingBoundary": bool(
            segmented_gate is not None and not bool(getattr(segmented_gate, "vad_segmentation_enabled", False))
        ),
        "segmentedProvider": bool(segmented_provider),
        "nativeRealtimeProvider": bool(native_realtime_provider),
        "stopStrategy": str(stop_strategy),
        "smartTurnAttached": smart_turn_processor is not None,
    }


def _analyzer_warmup_enabled() -> bool:
    explicit = os.getenv("SCRIBER_PREWARM_MODELS_ON_STARTUP", "").strip().lower()
    return bool(Config.MIC_ALWAYS_ON) or explicit in {"1", "true", "yes", "on"}


def _create_vad_analyzer(*, quiet_mic: bool = False):
    vad_analyzer = _AnalyzerCache.acquire_vad_analyzer()
    if not vad_analyzer:
        return None
    vad_analyzer = _optimize_silero_vad_instance(vad_analyzer)
    if quiet_mic and VADParams:
        try:
            vad_analyzer.set_sample_rate(Config.SAMPLE_RATE)
            params = vad_analyzer.params
            vad_analyzer.set_params(
                VADParams(
                    confidence=params.confidence,
                    start_secs=params.start_secs,
                    stop_secs=params.stop_secs,
                    min_volume=0.1,
                )
            )
        except Exception as exc:
            logger.debug(f"VAD param override failed: {exc}")
    return vad_analyzer


def _create_soniox_smart_turn_processor() -> UserTurnProcessor | None:
    """Create a session-owned Pipecat SmartTurn processor.

    ``TransportParams`` no longer accepts analyzers. SmartTurn must run after
    Soniox STT so its stop strategy sees both passthrough audio/VAD events and
    Soniox's finalized transcript. Explicit strategies also avoid Pipecat's
    implicit defaults and their optional dependency path.
    """
    analyzer = _AnalyzerCache.acquire_smart_turn_analyzer()
    if analyzer is None:
        return None
    return UserTurnProcessor(
        user_turn_strategies=UserTurnStrategies(
            start=[VADUserTurnStartStrategy()],
            stop=[
                TurnAnalyzerUserTurnStopStrategy(
                    turn_analyzer=analyzer,
                    wait_for_transcript=True,
                )
            ],
        )
    )


def _ordered_live_pipeline_steps(
    *,
    audio_input: FrameProcessor,
    vad_processor: FrameProcessor | None,
    vad_observer: FrameProcessor | None,
    segmented_gate: FrameProcessor | None,
    stt_service: FrameProcessor,
    smart_turn_processor: FrameProcessor | None,
    error_handler: FrameProcessor,
    transcript_callback: FrameProcessor | None,
    text_injector: FrameProcessor,
    provider_ingress_drain: FrameProcessor | None = None,
    silence_stop_observer: FrameProcessor | None = None,
) -> list[FrameProcessor]:
    """Return the canonical Pipecat live-microphone processor order."""
    steps: list[FrameProcessor] = [audio_input]
    if silence_stop_observer is not None:
        steps.append(silence_stop_observer)
    if vad_processor is not None:
        steps.append(vad_processor)
    if vad_observer is not None:
        steps.append(vad_observer)
    if segmented_gate is not None:
        # The gate observes/suppresses VAD boundaries before HTTP-style STT.
        steps.append(segmented_gate)
    steps.append(stt_service)
    if provider_ingress_drain is not None:
        # InputAudioRawFrame is a Pipecat SystemFrame while EndFrame uses the
        # independent control-frame lane.  This post-STT acknowledgement point
        # lets terminal buffered providers prove that every earlier audio
        # SystemFrame reached their ingress before EndFrame can overtake it.
        steps.append(provider_ingress_drain)
    if smart_turn_processor is not None:
        # SmartTurn needs STT audio passthrough plus finalized transcripts.
        steps.append(smart_turn_processor)
    steps.append(error_handler)
    if transcript_callback is not None:
        steps.append(transcript_callback)
    steps.append(text_injector)
    return steps


def _redact_provider_error_text(message: str) -> str:
    text = str(message or "").replace("\x00", "")
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [REDACTED]", text)
    text = re.sub(r"(?i)\bToken\s+[A-Za-z0-9._~+/=-]+", "Token [REDACTED]", text)
    return text


_MIC_DEVICE_CACHE_LOCK = threading.Lock()
_MIC_DEVICE_CACHE: dict[tuple[int, str, str, int, int], tuple[float, str]] = {}


def invalidate_mic_device_resolution_cache() -> None:
    """Clear cached microphone-name-to-index resolutions."""
    with _MIC_DEVICE_CACHE_LOCK:
        _MIC_DEVICE_CACHE.clear()


def _mic_device_resolution_cache_ttl() -> float:
    return env_float(
        "SCRIBER_MIC_DEVICE_CACHE_TTL_SEC",
        # Native endpoint notifications and Settings changes explicitly
        # invalidate this cache. A ten-second default made every longer
        # dictation pay PortAudio enumeration again on the next hotkey even
        # though the device generation had not changed.
        3600.0,
        minimum=0.0,
        maximum=86400.0,
    )


def _mic_device_cache_key(
    sd_module, device_name: str, sample_rate: int, channels: int
) -> tuple[int, str, str, int, int]:
    return (
        id(sd_module),
        str(device_name or "default"),
        str(getattr(Config, "FAVORITE_MIC", "") or ""),
        int(sample_rate),
        int(channels),
    )


def _get_cached_mic_resolution(key: tuple[int, str, str, int, int]) -> str | None:
    ttl = _mic_device_resolution_cache_ttl()
    if ttl <= 0:
        return None
    now = _pl().time.monotonic()
    with _MIC_DEVICE_CACHE_LOCK:
        cached = _MIC_DEVICE_CACHE.get(key)
        if not cached:
            return None
        cached_at, resolved = cached
        if now - cached_at > ttl:
            _MIC_DEVICE_CACHE.pop(key, None)
            return None
        return resolved


def _set_cached_mic_resolution(key: tuple[int, str, str, int, int], resolved: str) -> None:
    if _mic_device_resolution_cache_ttl() <= 0:
        return
    with _MIC_DEVICE_CACHE_LOCK:
        _MIC_DEVICE_CACHE[key] = (_pl().time.monotonic(), resolved)


def _resolve_mic_device(device_name: str) -> str:
    """Resolve a saved device name to the current device index.

    The mic device setting now stores the device NAME (stable across reboots)
    instead of the index (which can change). This function looks up the current
    index for the named device, falling back to 'default' if not found.

    If a FAVORITE_MIC is set and available, it will be used instead of the
    selected device. This allows users to have a preferred mic that is
    automatically used whenever it's connected.
    """
    try:
        import sounddevice as sd
    except Exception as exc:
        logger.warning(f"Sounddevice unavailable while resolving microphone ({exc}); using default")
        return "default"

    sample_rate = int(getattr(Config, "SAMPLE_RATE", 16000) or 16000)
    requested_channels = max(1, int(getattr(Config, "CHANNELS", 1) or 1))
    cache_key = _mic_device_cache_key(sd, device_name, sample_rate, requested_channels)
    cached = _get_cached_mic_resolution(cache_key)
    if cached:
        return cached

    def remember(resolved: str) -> str:
        _set_cached_mic_resolution(cache_key, resolved)
        return resolved

    with get_device_guard_lock():
        resolved = resolve_input_microphone_device(
            sd,
            device_name=device_name,
            favorite_name=getattr(Config, "FAVORITE_MIC", "") or "",
            sample_rate=sample_rate,
            channels=requested_channels,
            logger=logger,
        )
    return remember(resolved)


def _resolve_live_mic_capture_device(
    mic_prewarm_manager: object | None,
) -> tuple[str, bool]:
    """Return the capture device plus whether it came from the warm lease."""

    leased_device = getattr(
        mic_prewarm_manager,
        "leased_capture_device_preference",
        None,
    )
    if callable(leased_device):
        try:
            resolved = leased_device(
                sample_rate=int(getattr(Config, "SAMPLE_RATE", 16000) or 16000),
                target_channels=max(
                    1,
                    int(getattr(Config, "CHANNELS", 1) or 1),
                ),
                block_size=max(
                    64,
                    int(getattr(Config, "MIC_BLOCK_SIZE", 512) or 512),
                ),
            )
            if resolved not in (None, ""):
                return str(resolved), True
        except Exception as exc:
            logger.debug(
                "Could not reuse the idle microphone route; resolving it normally: {}",
                type(exc).__name__,
            )
    return _pl()._resolve_mic_device(Config.MIC_DEVICE), False
