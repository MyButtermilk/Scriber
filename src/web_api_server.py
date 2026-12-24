"""HTTP middleware, server runner, and background startup initialization for src.web_api."""

from __future__ import annotations

import asyncio
import importlib
import re
import signal
import sys
import threading
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web

from src.api.http_security import origin_allowed
from src.api.live_mic_routes import LiveMicOutcome, PushToTalkCommand
from src.core.logging_setup import setup_logging
from src.core.ws_contracts import error_event
from src.data.free_space import is_worth_reclaiming, reclaim_free_space
from src.runtime.cancellation import to_thread_cancellation_barrier
from src.runtime.capture_time_encoder import remove_abandoned_uploads
from src.runtime.env_values import env_int
from src.runtime.provider_replay import ProviderReplayExecution
from src.runtime.user_idle import seconds_since_input

if TYPE_CHECKING:
    from src.web_api import ScriberWebController


def _wa() -> Any:
    module = sys.modules.get("src.web_api")
    if module is None:
        module = importlib.import_module("src.web_api")
    return module


@dataclass(frozen=True, slots=True)
class _LiveMicReplayAdapter:
    pending_activations: Mapping[str, Mapping[str, Any]]
    activate_replay: Callable[
        [dict[str, Any], PushToTalkCommand | None],
        Awaitable[tuple[ProviderReplayExecution, dict[str, Any]]],
    ]
    state: Callable[[], dict[str, Any]]

    @property
    def pending_activation(self) -> bool:
        return bool(self.pending_activations)

    async def activate(
        self, marker: Mapping[str, Any], push_to_talk: PushToTalkCommand | None = None
    ) -> LiveMicOutcome:
        await self.activate_replay(dict(marker), push_to_talk)
        return LiveMicOutcome(status=200, payload=self.state())


_PROVIDER_REPLAY_ROUTE_PREFIX = "/api/runtime/benchmark/provider-replay"


def _provider_replay_audio_preparation_snapshot(provider: str) -> str | None:
    normalized = str(provider or "").strip().lower()
    if normalized == "microsoft":
        enabled = _wa().os.getenv(
            "SCRIBER_AZURE_MAI_CAPTURE_TIME_MP3",
            "0",
        ).strip().lower() not in {"0", "false", "no", "off"}
        return "capture_time_ffmpeg_mp3_v1" if enabled else "post_stop_ffmpeg_mp3_v1"
    if normalized == "speechmatics":
        enabled = _wa().os.getenv(
            "SCRIBER_SPEECHMATICS_CAPTURE_TIME_WAV",
            "0",
        ).strip().lower() not in {"0", "false", "no", "off"}
        return "wav_pcm16_file_v1" if enabled else "python_reserved_wav_header_v1"
    return None


def _unexpected_api_error_payload() -> dict[str, Any]:
    """Return the generic public boundary for an unexpected API exception."""

    return error_event(
        "Scriber could not complete this request. Please try again.",
        title="Request failed",
        category="internal_error",
        code="internal_server_error",
        retryable=True,
    )


@web.middleware
async def cors_middleware(request: web.Request, handler):
    origin = request.headers.get("Origin")
    if origin and not origin_allowed(origin):
        return web.json_response({"message": "Origin not allowed"}, status=403)

    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as exc:
            resp = exc
        except Exception:
            # Keep full diagnostic context in the private local log while the
            # WebView always receives a bounded, credential-free JSON error.
            # Handling this inside the CORS middleware is intentional: aiohttp's
            # default 500 response otherwise has no CORS headers and browsers
            # misleadingly reduce it to "Failed to fetch".
            _wa().logger.exception(
                "Unhandled API request failed: {} {}",
                request.method,
                request.path,
            )
            resp = web.json_response(_unexpected_api_error_payload(), status=500)

    if origin:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        if request.headers.get(_wa()._PRIVATE_NETWORK_ACCESS_REQUEST_HEADER, "").lower() == "true":
            resp.headers[_wa()._PRIVATE_NETWORK_ACCESS_ALLOW_HEADER] = "true"
    else:
        resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,PUT,PATCH,DELETE,OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = f"Content-Type, Authorization, {_wa()._SESSION_TOKEN_HEADER}"
    return resp


@web.middleware
async def session_token_middleware(request: web.Request, handler):
    if request.method == "OPTIONS" or request.path == "/api/health":
        return await handler(request)

    token = _wa()._configured_session_token()
    if (
        token
        and _wa()._request_requires_session_token(request)
        and not _wa()._request_has_valid_session_token(request, token)
    ):
        return web.json_response({"message": "Session token required"}, status=401)

    return await handler(request)


def _safe_meeting_audio_inventory_reason(value: Any, *, default: str) -> str:
    reason = str(value or "").strip()
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", reason):
        return reason
    return default


def _group_meeting_audio_endpoints(endpoints: Any) -> dict[str, list[dict[str, Any]]]:
    """Return the public, redacted subset of a native endpoint inventory."""

    grouped: dict[str, list[dict[str, Any]]] = {"capture": [], "render": []}
    if not isinstance(endpoints, (list, tuple)):
        return grouped

    seen: dict[str, set[str]] = {"capture": set(), "render": set()}
    for endpoint in endpoints[:128]:
        if not isinstance(endpoint, Mapping):
            continue
        flow = str(endpoint.get("flow", "")).strip().lower()
        endpoint_hash = str(endpoint.get("endpointIdHash", "")).strip().lower()
        friendly_name = str(endpoint.get("friendlyName", "")).strip()[:160]
        if flow not in grouped or not re.fullmatch(r"[0-9a-f]{8,128}", endpoint_hash):
            continue
        if endpoint_hash in seen[flow]:
            continue
        seen[flow].add(endpoint_hash)
        if not friendly_name:
            friendly_name = "Microphone" if flow == "capture" else "Playback device"
        roles = endpoint.get("defaultRoles")
        grouped[flow].append(
            {
                "endpointIdHash": endpoint_hash,
                "friendlyName": friendly_name,
                "isDefault": bool(endpoint.get("isDefault")),
                "defaultRoles": [
                    str(role) for role in roles[:4] if str(role) in {"console", "communications", "multimedia"}
                ]
                if isinstance(roles, (list, tuple))
                else [],
            }
        )
    return grouped


async def run_server(host: str, port: int) -> None:
    _wa()._validate_server_bind_security(host, _wa()._configured_session_token())
    loop = asyncio.get_running_loop()
    previous_loop_exception_handler = loop.get_exception_handler()
    loop.set_exception_handler(_wa()._backend_loop_exception_handler(previous_loop_exception_handler))
    controller = _wa().ScriberWebController(loop)
    force_process_exit = _wa()._should_force_process_exit_after_shutdown()

    stop_event = asyncio.Event()
    app = _wa().create_app(controller)
    app[_wa().APP_SHUTDOWN_EVENT] = stop_event
    # Bound HTTP/WebSocket drain during shutdown instead of aiohttp's 60s default
    # so Quit and updater handoff reach persistence cleanup well within Tauri's 6s window.
    runner = web.AppRunner(app, shutdown_timeout=2.0)
    site: web.TCPSite | None = None
    runner_ready = False
    site_started = False
    shutdown_requested = False
    background_init_task: asyncio.Task | None = None
    previous_signal_handlers: dict[int, Any] = {}
    force_exit_timer: threading.Timer | None = None

    def _request_stop(*_args: Any) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    try:
        await runner.setup()
        runner_ready = True
        site = web.TCPSite(runner, host=host, port=port)
        await site.start()
        site_started = True
        controller.register_hotkeys()
        _wa().logger.info(f"Scriber web API listening on http://{host}:{port} (ws://{host}:{port}/ws)")

        # Start background initialization (improves first recording latency)
        background_init_task = asyncio.create_task(_wa()._background_init(controller), name="background_init")

        for sig in (signal.SIGINT, getattr(signal, "SIGTERM", signal.SIGINT)):
            try:
                previous_signal_handlers[int(sig)] = signal.getsignal(sig)
                signal.signal(sig, _request_stop)
            except Exception:  # pragma: no cover - platform dependent
                pass

        await stop_event.wait()
        shutdown_requested = True
        _wa().logger.info("Scriber web API shutdown requested")
    finally:
        controller.begin_shutdown()
        if shutdown_requested and force_process_exit:
            force_exit_timer = _wa()._arm_force_process_exit_after_shutdown()
        if site_started and site is not None:
            try:
                await site.stop()
            except Exception:
                _wa().logger.exception("Scriber API listener shutdown failed")
        if background_init_task is not None and not background_init_task.done():
            background_init_task.cancel()
            await asyncio.gather(background_init_task, return_exceptions=True)
        try:
            await controller.stop_listening()
        except Exception:
            _wa().logger.exception("Scriber live-mic shutdown failed")
        try:
            await controller.drain_background_tasks_for_shutdown()
        except Exception:
            _wa().logger.exception("Scriber background shutdown drain failed")
        try:
            controller.shutdown()
        except Exception:
            _wa().logger.exception("Scriber controller shutdown failed")
        try:
            if runner_ready:
                await runner.cleanup()
        except Exception:
            _wa().logger.exception("Scriber HTTP runner cleanup failed")
        try:
            controller.close_persistence_stores()
        except Exception:
            _wa().logger.exception("Scriber persistence cleanup failed")
        _wa().logger.info("Scriber web API shutdown cleanup complete")
        for sig_value, previous_handler in previous_signal_handlers.items():
            try:
                signal.signal(sig_value, previous_handler)
            except Exception as exc:  # pragma: no cover - platform dependent
                _wa().logger.debug("Signal-handler restoration failed: {}", type(exc).__name__)
        if force_exit_timer is not None:
            force_exit_timer.cancel()
        loop.set_exception_handler(previous_loop_exception_handler)
        if shutdown_requested and force_process_exit:
            _wa().os._exit(0)


async def _background_init(controller: ScriberWebController) -> None:
    """Background initialization after server starts.

    Runs asynchronously to avoid blocking server startup:
    1. Load transcripts from database
    2. Prewarm native Tauri overlay endpoint
    3. Optionally prewarm ML models (VAD, SmartTurn)
    4. Optionally pre-import configured STT service

    Provider/model prewarm is opt-in to keep idle memory low in installed builds.
    """
    await asyncio.sleep(0.1)  # Yield to let server start accepting connections

    async def _prewarm_overlay() -> None:
        try:
            from src.native_overlay import get_overlay

            # In installed Tauri builds, this verifies the shell IPC overlay
            # endpoint without importing any GUI runtime into the backend.
            await asyncio.to_thread(get_overlay, on_stop=None)
            _wa().logger.info("Native overlay endpoint prewarmed")
        except Exception as e:
            _wa().logger.debug(f"Overlay prewarm skipped: {e}")

    async def _prewarm_provider_http_transport() -> None:
        """Create the bounded shared pool without issuing provider traffic."""

        try:
            await controller._provider_http_transport.session()
            _wa().logger.debug("Provider HTTP connection pool initialized")
        except Exception as e:
            # A later provider request retries normal lazy construction. Pool
            # setup performs no DNS lookup or network request, so failure here
            # must not prevent the local server from becoming ready.
            _wa().logger.debug(f"Provider HTTP pool initialization skipped: {e}")

    async def _prewarm_models() -> None:
        try:

            def _warm_analyzers() -> None:
                # Register the lightweight Settings cache-discard callback
                # before any analyzer construction begins. A concurrent VAD
                # disable is then either delivered directly or consumed from
                # the pending flag by the lazy loader.
                _wa()._load_scriber_pipeline_runtime()
                from src.pipeline import _AnalyzerCache, _live_analyzer_requirements

                needs_vad, uses_smart_turn = _live_analyzer_requirements(_wa().Config.DEFAULT_STT_SERVICE)
                _AnalyzerCache.prewarm(
                    include_vad=needs_vad,
                    include_smart_turn=uses_smart_turn,
                )

            await asyncio.to_thread(_warm_analyzers)
            _wa().logger.info("One-shot ML analyzer warmup ready (first recording will start faster)")
        except Exception as e:
            _wa().logger.debug(f"Cache prewarm skipped: {e}")

    async def _prewarm_stt() -> None:
        try:
            await asyncio.to_thread(_wa()._prewarm_stt_service, _wa().Config.DEFAULT_STT_SERVICE)
            _wa().logger.info(f"STT service '{_wa().Config.DEFAULT_STT_SERVICE}' preloaded")
        except Exception as e:
            _wa().logger.debug(f"STT prewarm skipped: {e}")

    async def _sync_idle_mic_prewarm() -> None:
        try:
            active = await controller._sync_startup_idle_mic_prewarm()
            _wa().logger.info(
                "Startup idle microphone prewarm synchronized "
                f"(active={active}, configured={bool(_wa().Config.MIC_ALWAYS_ON)})"
            )
        except Exception as e:
            _wa().logger.debug(f"Startup idle microphone prewarm sync skipped: {e}")

    async def _load_startup_data() -> None:
        try:
            await asyncio.to_thread(controller._load_transcripts_from_db)
            controller._transcripts_loaded = True
            _wa().logger.info("Database-backed transcript history initialized")
        except Exception as e:
            _wa().logger.warning(f"Background transcript load failed: {e}")

        # Only this scan recovers jobs that were running when Scriber stopped. A
        # short database lock must not leave them in "processing" until a restart.
        for retry_delay in (*_STARTUP_JOB_SCAN_RETRY_SECONDS, None):
            try:
                resumed = await controller.resume_pending_jobs(limit=25, recover_running=True)
                if resumed:
                    _wa().logger.info(f"Resumed {resumed} pending background job(s)")
                break
            except Exception as e:
                _wa().logger.warning("Background job resume failed ({})", type(e).__name__)
            if retry_delay is None or controller._shutting_down:
                break
            await asyncio.sleep(retry_delay)

    background_tasks = [
        _sync_idle_mic_prewarm(),
        _load_startup_data(),
        _prewarm_overlay(),
        _prewarm_provider_http_transport(),
        _prewarm_meeting_finalizer(),
        _maintain_database(controller),
    ]
    if _wa()._prewarm_models_on_startup():
        background_tasks.append(_prewarm_models())
    else:
        _wa().logger.debug("Startup ML model prewarm skipped; enable SCRIBER_PREWARM_MODELS_ON_STARTUP=1 to restore")
    if _wa()._prewarm_stt_on_startup():
        background_tasks.append(_prewarm_stt())
    else:
        _wa().logger.debug("Startup STT import prewarm skipped; enable SCRIBER_PREWARM_STT_ON_STARTUP=1 to restore")

    await asyncio.gather(*background_tasks)


_STARTUP_JOB_SCAN_RETRY_SECONDS = (2.0, 10.0, 30.0)
_DATABASE_MAINTENANCE_DELAY_SECONDS = 60.0
_RECLAIM_IDLE_SECONDS = 300.0
_RECLAIM_RETRY_SECONDS = 60.0


async def _prewarm_meeting_finalizer() -> None:
    # Its first use would otherwise import it on the event loop.
    try:
        if (_wa().data_dir() / "meetings").is_dir():
            await asyncio.to_thread(_wa()._lazy_export, "MeetingFinalizer")
    except Exception as e:
        _wa().logger.debug(f"Meeting finalizer import skipped: {e}")


async def _maintain_database(controller: ScriberWebController) -> None:
    # Nothing here is a prerequisite: writers keep the search indexes in step.
    # The checks read tens of megabytes, so leave the first recordings and
    # history pages alone and run one step after the other.
    await asyncio.sleep(_DATABASE_MAINTENANCE_DELAY_SECONDS)
    # Shutdown cancels this task and then closes the stores. The barrier lets a
    # step already running in its thread finish before that.
    for verify in (
        remove_abandoned_uploads,
        _wa().db.verify_search_index,
        controller._transcript_artifacts.verify_search_index,
    ):
        if controller._shutting_down:
            return
        try:
            await to_thread_cancellation_barrier(verify)
        except Exception as e:
            _wa().logger.warning("Startup maintenance step failed ({})", type(e).__name__)
    try:
        compact = controller._latency_metrics_store.compact_expanded_reports
        while not controller._shutting_down:
            if not await to_thread_cancellation_barrier(compact):
                break
            # Small transactions leave the writer lock to a dictation in between.
            await asyncio.sleep(0.05)
    except Exception as e:
        _wa().logger.warning("Timing report compaction failed ({})", type(e).__name__)
    try:
        await _reclaim_database_space(controller)
    except Exception as e:
        _wa().logger.warning("Database space could not be reclaimed ({})", type(e).__name__)


async def _reclaim_database_space(controller: ScriberWebController) -> None:
    """Shrink a database with much free space once nobody is at the computer."""
    if not await to_thread_cancellation_barrier(lambda: is_worth_reclaiming(_wa().db._get_connection())):
        return

    def unattended() -> bool:
        return seconds_since_input() >= _RECLAIM_IDLE_SECONDS and not (
            controller._shutting_down
            or controller._is_listening
            or controller._is_stopping
            or controller._running_tasks
            or controller._summary_tasks
            or controller._meeting_tasks
            or controller._meeting_recorders
            or controller._meeting_import_tasks
            or controller._live_mic_finalizer_tasks
        )

    while not controller._shutting_down:
        if unattended():
            gained = await to_thread_cancellation_barrier(
                lambda: reclaim_free_space(_wa().db._get_connection(), Path(_wa().db._DB_PATH), unattended)
            )
            if gained is not None:
                _wa().logger.info("Returned {} MB of unused database space", gained // 1_000_000)
                return
        await asyncio.sleep(_RECLAIM_RETRY_SECONDS)


_PREWARM_RUNTIME_MODULES: dict[str, str] = {
    "soniox": "pipecat.services.soniox.stt",
    "assemblyai_realtime": "pipecat.services.assemblyai.stt",
    "google": "pipecat.services.google.stt",
    "gemini_realtime": "src.gemini_realtime_stt",
    "elevenlabs": "pipecat.services.elevenlabs.stt",
    "deepgram": "pipecat.services.deepgram.stt",
    "deepgram_async": "src.cloud_async_stt",
    "gemini_stt": "src.cloud_async_stt",
    "gladia_async": "src.cloud_async_stt",
    "openai_async": "src.cloud_async_stt",
    "openrouter_stt": "src.cloud_async_stt",
    "speechmatics_async": "src.cloud_async_stt",
    "openai": "pipecat.services.openai.stt",
    "gladia": "pipecat.services.gladia.stt",
    "groq": "pipecat.services.groq.stt",
    "speechmatics": "pipecat.services.speechmatics.stt",
}
_PREWARM_DIRECT_MODULES: dict[str, str] = {
    "assemblyai": "src.assemblyai_async_stt",
    "mistral": "src.mistral_stt",
    "mistral_async": "src.mistral_stt",
    "smallest": "src.smallest_stt",
    "smallest_async": "src.smallest_stt",
    "modulate": "src.modulate_stt",
    "modulate_async": "src.modulate_stt",
    "meta_stt": "src.meta_stt",
    "meta_stt_async": "src.meta_stt",
    "azure_mai": "src.azure_mai_stt",
}


def _prewarm_stt_service(service_name: str) -> None:
    """Pre-import the configured STT service module to avoid first-hotkey import delay."""
    try:
        runtime_mod = _PREWARM_RUNTIME_MODULES.get(service_name)
        if runtime_mod is not None:
            _wa().import_provider_runtime_module(service_name, runtime_mod)
            return
        direct_mod = _PREWARM_DIRECT_MODULES.get(service_name)
        if direct_mod is not None:
            import importlib

            importlib.import_module(direct_mod)
    except ImportError as e:
        _wa().logger.debug(f"Could not prewarm STT service {service_name}: {e}")


def main() -> None:
    add_stderr = _wa().os.getenv("SCRIBER_LOG_STDERR", "1").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }
    try:
        setup_logging(component="web_api", force=True, add_stderr=add_stderr)
    except OSError as exc:
        # Another program may hold a log file open. Diagnostics are optional, and
        # setup_logging has already switched them off cleanly.
        print(f"Diagnostic logging unavailable ({type(exc).__name__}); starting without it", file=sys.stderr)
    host = _wa().os.getenv("SCRIBER_WEB_HOST", "127.0.0.1")
    port = env_int("SCRIBER_WEB_PORT", 8765, minimum=1, maximum=65535)
    asyncio.run(_wa().run_server(host, port))
