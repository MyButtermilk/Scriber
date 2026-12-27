"""Local polishing lifecycle/prewarm, WebSocket broadcast lanes, and live post-processing/injection."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC
from importlib import import_module
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from aiohttp import web

from src.core.error_diagnostics import exception_diagnostics
from src.core.logging_setup import emit_event
from src.core.provider_errors import ProviderUserError, provider_user_error
from src.core.state_machine import RecordingState
from src.core.ws_contracts import (
    audio_level_event,
    dictation_insertion_skipped_event,
    error_event,
    history_updated_event,
    input_warning_event,
    local_polishing_model_progress_event,
    post_processing_fallback_used_event,
    status_event,
    transcript_event,
    validate_event_payload,
    version_event_payload,
)
from src.local_polishing import LocalPolishingError
from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.dictation_target import DictationInsertion
from src.runtime.provider_replay import ProviderReplayExecution
from src.soniox_region import soniox_rest_api_base_url
from src.web_api_meeting_levels import MeetingLevels
from src.web_api_models import TranscriptRecord

if TYPE_CHECKING:
    from src.injector import InjectionTargetGuard


_WS_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False)
_OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
_OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"


def _wa() -> Any:
    return sys.modules["src.web_api"]


class _WebApiWsPolishingMixin:
    """Local polishing lifecycle/prewarm, WebSocket broadcast lanes, and live post-processing/injection."""

    def get_local_polishing_models(self) -> dict[str, Any]:
        """Return the bounded, authoritative local-model lifecycle snapshot."""

        return self._local_polisher.state().to_dict()

    def _local_polishing_model_snapshot(self, variant: str) -> dict[str, Any] | None:
        state = self.get_local_polishing_models()
        for model in state.get("models", []):
            if isinstance(model, dict) and model.get("variant") == variant:
                return model
        return None

    async def _broadcast_local_polishing_model(self, variant: str) -> None:
        model = self._local_polishing_model_snapshot(variant)
        if model is not None:
            await self.broadcast(local_polishing_model_progress_event(model))

    async def _watch_local_polishing_operation(self, operation_id: str, variant: str) -> None:
        last_payload: dict[str, Any] | None = None
        try:
            while not self._shutting_down:
                model = self._local_polishing_model_snapshot(variant)
                if model is None or model.get("operationId") != operation_id:
                    return
                payload = local_polishing_model_progress_event(model)
                if payload != last_payload:
                    await self.broadcast(payload)
                    last_payload = payload
                if model.get("status") in {"ready", "error", "cancelled"}:
                    return
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _wa().logger.debug(
                "Local-polishing progress watcher stopped: {}",
                type(exc).__name__,
            )
        finally:
            task = asyncio.current_task()
            if self._local_polishing_watch_tasks.get(operation_id) is task:
                self._local_polishing_watch_tasks.pop(operation_id, None)

    def _ensure_local_polishing_operation_watcher(self, operation_id: str, variant: str) -> None:
        existing = self._local_polishing_watch_tasks.get(operation_id)
        if existing is not None and not existing.done():
            return
        if self._shutting_down or self._loop.is_closed():
            return
        task = self._loop.create_task(
            self._watch_local_polishing_operation(operation_id, variant),
            name=f"local_polishing_install_{variant}",
        )
        self._local_polishing_watch_tasks[operation_id] = task

    async def install_local_polishing_model(self, variant: str) -> dict[str, Any]:
        operation_id = await self._local_polisher.install(variant)
        self._ensure_local_polishing_operation_watcher(operation_id, variant)
        model = self._local_polishing_model_snapshot(variant) or {
            "variant": variant,
            "status": "downloading",
        }
        return {"operationId": operation_id, **model}

    async def cancel_local_polishing_operation(self, operation_id: str) -> dict[str, Any]:
        operation = await self._local_polisher.cancel(operation_id)
        payload = operation.to_dict()
        await self.broadcast(local_polishing_model_progress_event(payload))
        return payload

    async def remove_local_polishing_model(self, variant: str) -> dict[str, Any]:
        if (
            str(_wa().Config.POST_PROCESSING_ENGINE).strip().lower() == "local"
            and str(_wa().Config.LOCAL_POLISHING_VARIANT).strip().lower() == variant
        ):
            raise LocalPolishingError(
                "selected_model",
                "The selected local-polishing model cannot be removed.",
            )
        await self._local_polisher.remove(variant)
        model = self._local_polishing_model_snapshot(variant) or {
            "variant": variant,
            "status": "not_installed",
            "installed": False,
        }
        await self.broadcast(local_polishing_model_progress_event(model))
        return model

    def _schedule_live_provider_tls_prewarm(
        self,
        provider: str | None,
        *,
        post_process: bool,
        recording: asyncio.Task[Any] | None = None,
    ) -> None:
        """Warm keep-alive TCP+TLS sockets in the background while the user speaks."""
        if self._shutting_down or self._loop.is_closed():
            return
        transport = getattr(self, "_provider_http_transport", None)
        prewarm_origin = getattr(transport, "prewarm_origin", None)
        if not callable(prewarm_origin):
            return
        spawn = self._spawn_detached
        targets: list[tuple[str, str]] = []
        prov = str(provider or "").strip().lower()
        if prov == "azure_mai":
            region = str(getattr(_wa().Config, "AZURE_MAI_REGION", "northeurope") or "northeurope").strip().lower()
            targets.append(
                (
                    f"https://{region}.api.cognitive.microsoft.com/speechtotext/transcriptions:transcribe?api-version=2025-10-15",
                    "azure_mai",
                )
            )
        elif prov == "soniox_async" or (
            prov == "soniox" and str(getattr(_wa().Config, "SONIOX_MODE", "realtime") or "").strip().lower() == "async"
        ):
            soniox_base = soniox_rest_api_base_url(getattr(_wa().Config, "SONIOX_REGION", "us")).rstrip("/")
            targets.append((f"{soniox_base}/files", "soniox_async"))
        elif prov == "openrouter_stt":
            targets.append(("https://openrouter.ai/api/v1/audio/transcriptions", "openrouter_stt"))
        elif prov == "openai_async":
            targets.append(("https://api.openai.com/v1/audio/transcriptions", "openai_async"))
        elif prov == "deepgram_async":
            targets.append(("https://api.deepgram.com/v1/listen", "deepgram_async"))
        elif prov == "speechmatics_async":
            endpoint = urlsplit(
                str(
                    _wa().os.getenv("SCRIBER_SPEECHMATICS_BATCH_BASE_URL") or "https://asr.api.speechmatics.com/v2"
                ).strip()
            )
            # A configured address can hold secrets anywhere behind its host.
            if endpoint.scheme == "https" and endpoint.netloc and "@" not in endpoint.netloc:
                targets.append((f"https://{endpoint.netloc}/", "speechmatics_async"))
        elif prov in {"mistral", "mistral_async"}:
            targets.append(("https://api.mistral.ai/v1/audio/transcriptions", prov))
        elif prov == "assemblyai":
            targets.append(("https://api.assemblyai.com/v2/upload", "assemblyai"))
        elif prov == "gemini_stt":
            targets.append(("https://generativelanguage.googleapis.com/", "gemini_stt"))
        elif prov == "gladia_async":
            targets.append(("https://api.gladia.io/v2/upload", "gladia_async"))
        elif prov == "smallest_async":
            targets.append(("https://api.smallest.ai/waves/v1/pulse/get_text", "smallest_async"))
        elif prov == "modulate_async":
            targets.append(("https://modulate-developer-apis.com/api/velma-2-stt-batch", "modulate_async"))
        elif prov == "meta_stt_async":
            targets.append(("https://api.meta.ai/v1/asr/transcribe", "meta_stt_async"))

        if post_process and str(_wa().Config.POST_PROCESSING_ENGINE or "cloud").strip().lower() == "cloud":
            # The first import also loads the model adapters. Do that work off
            # the event loop while recording, without creating a prompt or
            # starting a generation. Stop still imports normally on a miss.
            if "src.post_processing" not in sys.modules:
                spawn(
                    asyncio.to_thread(import_module, "src.post_processing"),
                    name="live-mic-post-processing-import",
                )
            pp_model = (
                str(_wa().Config.POST_PROCESSING_MODEL or _wa().Config.DEFAULT_POST_PROCESSING_MODEL or "")
                .strip()
                .lower()
            )
            if pp_model.startswith("cerebras/"):
                targets.append(("https://api.cerebras.ai/v1/chat/completions", "cerebras"))
            elif "/" in pp_model:
                targets.append((_OPENROUTER_CHAT_URL, "openrouter"))
            elif pp_model.startswith("gpt-"):

                async def warm_openai_sdk() -> None:
                    providers_mod = await asyncio.to_thread(import_module, "src.summarization_providers")
                    await asyncio.to_thread(providers_mod._load_openai_sdk)
                    prewarm_openai = getattr(providers_mod, "prewarm_openai_http_origin", None)
                    if callable(prewarm_openai):
                        await prewarm_openai()

                spawn(warm_openai_sdk(), name="live-mic-openai-sdk-import")
            elif pp_model.startswith("gemini"):
                targets.append(("https://generativelanguage.googleapis.com/", "gemini"))
            elif pp_model.startswith("muse-spark"):
                targets.append(("https://api.meta.ai/v1/chat/completions", "meta"))

        seen: set[str] = set()
        for url, label in targets:
            if url in seen:
                continue
            seen.add(url)
            spawn(
                prewarm_origin(url, provider=label),
                name=f"live-tls-prewarm-{label}",
            )
        if recording is not None and targets:
            # Stop clears the pipeline task before the provider request starts.
            spawn(
                transport.keep_origins_warm(
                    targets,
                    until=recording,
                    active=lambda: self._pipeline_task is recording,
                ),
                name="live-tls-keep-warm",
            )

    def _schedule_local_polishing_prewarm(self, variant: str) -> None:
        normalized = str(variant or "").strip().lower()
        if normalized != "qad_q4_0" or self._shutting_down or self._loop.is_closed():
            return
        existing = self._local_polishing_prewarm_tasks.get(normalized)
        if self._local_polishing_prewarm_target == normalized and existing is not None and not existing.done():
            return
        for stale_task in tuple(self._local_polishing_prewarm_tasks.values()):
            if not stale_task.done():
                stale_task.cancel()
        self._local_polishing_prewarm_target = normalized

        async def prewarm() -> None:
            try:
                ready = await self._local_polisher.prewarm(normalized)
                if not ready:
                    _wa().logger.warning("Local-polishing prewarm was unavailable for {}", normalized)
                await self._broadcast_local_polishing_model(normalized)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _wa().logger.warning(
                    "Local-polishing prewarm failed for {}: {}",
                    normalized,
                    type(exc).__name__,
                )

        task = self._loop.create_task(
            prewarm(),
            name=f"local_polishing_prewarm_{normalized}",
        )
        self._local_polishing_prewarm_tasks[normalized] = task
        task.add_done_callback(
            lambda completed, selected=normalized: self._on_local_polishing_prewarm_done(
                selected,
                completed,
            )
        )

    def _on_local_polishing_prewarm_done(self, variant: str, task: asyncio.Task) -> None:
        if self._local_polishing_prewarm_tasks.get(variant) is task:
            self._local_polishing_prewarm_tasks.pop(variant, None)
            if self._local_polishing_prewarm_target == variant:
                self._local_polishing_prewarm_target = None
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            _wa().logger.debug(
                "Local-polishing prewarm task stopped: {}",
                type(exc).__name__,
            )

    async def _cancel_local_polishing_prewarms(self) -> None:
        self._local_polishing_prewarm_target = None
        tasks = [task for task in self._local_polishing_prewarm_tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _refresh_client_snapshots(self) -> None:
        # Membership changes are synchronous on the event loop. Recorder
        # threads only read the published snapshot, never the mutable clients.
        self._clients_snapshot = tuple(self._clients)
        self._client_count = len(self._clients)
        self._meeting_levels = MeetingLevels(self._clients)

    async def add_client(self, ws: web.WebSocketResponse) -> None:
        # Older WebViews never negotiate subscriptions and keep their original cadence.
        self._clients[ws] = "legacy"
        self._client_send_locks[ws] = asyncio.Lock()
        self._refresh_client_snapshots()
        wake = getattr(self, "_meeting_detection_wake", None)
        if wake is not None:
            wake.set()

    async def remove_client(self, ws: web.WebSocketResponse) -> None:
        if self._clients.pop(ws, None) is not None:
            self._client_send_locks.pop(ws, None)
            self._refresh_client_snapshots()

    def set_meeting_level_mode(self, ws: web.WebSocketResponse, mode: str) -> None:
        if ws in self._clients and self._clients[ws] != mode and mode in ("meter", "presence", "off"):
            self._clients[ws] = mode
            self._meeting_levels = MeetingLevels(self._clients)

    async def send_client_text(self, ws: web.WebSocketResponse, message: str) -> bool:
        """Serialize all writes to one WebSocket and enforce a send deadline."""
        if ws.closed:
            return False
        send_lock = self._client_send_locks.get(ws)
        if send_lock is None:
            return False
        try:
            async with send_lock:
                async with asyncio.timeout(_wa()._WS_SEND_TIMEOUT_SECONDS):
                    await ws.send_str(message)
            return True
        except TimeoutError, ConnectionError, RuntimeError:
            return False

    async def _send_broadcast_client(self, ws: web.WebSocketResponse, message: str) -> web.WebSocketResponse | None:
        try:
            return None if await self.send_client_text(ws, message) else ws
        except Exception:
            return ws

    async def broadcast(self, payload: dict[str, Any]) -> None:
        payload_to_send = payload
        if self._validate_ws_contracts:
            payload_to_send = version_event_payload(payload)
            validate_event_payload(payload_to_send)

        clients = self._clients_snapshot
        if payload.get("type") == "meeting_audio_level":
            clients = self._meeting_levels.clients(payload["meetingId"], payload["source"])
        if not clients:
            return

        if payload_to_send is payload:
            payload_to_send = version_event_payload(payload)
        msg = _WS_JSON_ENCODER.encode(payload_to_send)

        if len(clients) == 1:
            if await self._send_broadcast_client(clients[0], msg) is not None:
                await self.remove_client(clients[0])
            return
        results = await asyncio.gather(
            *(self._send_broadcast_client(ws, msg) for ws in clients),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, web.WebSocketResponse):
                await self.remove_client(result)

    async def _drain_audio_broadcasts(self) -> None:
        while self._pending_audio_payload is not None and not self._shutting_down:
            payload = self._pending_audio_payload
            self._pending_audio_payload = None
            await self.broadcast(payload)

    def _on_audio_broadcast_done(self, task: asyncio.Task) -> None:
        if self._audio_broadcast_task is task:
            self._audio_broadcast_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.debug(f"Audio-level broadcast warning: {exc}")
        if self._pending_audio_payload is not None and not self._shutting_down:
            self._enqueue_audio_broadcast(self._pending_audio_payload)

    def _enqueue_audio_broadcast(self, payload: dict[str, Any]) -> None:
        self._pending_audio_payload = payload
        if self._audio_broadcast_task is not None and not self._audio_broadcast_task.done():
            return
        task = self._loop.create_task(self._drain_audio_broadcasts(), name="audio_level_broadcast")
        self._audio_broadcast_task = task
        task.add_done_callback(self._on_audio_broadcast_done)

    def _enqueue_control_broadcast(self, payload: dict[str, Any]) -> None:
        """Coalesce state-like events by type while a client send is pending."""
        if self._shutting_down or self._loop.is_closed():
            return
        event_type = str(payload.get("type") or "state")
        if event_type == "transcript_progress":
            # Concurrent imports must not evict each other's measurements.
            event_type = f"transcript_progress:{payload['transcriptId']}"
        elif event_type == "summary_preview":
            event_type = f"summary_preview:{payload['transcriptId']}"
        elif event_type == "meeting_audio_level":
            # Never mistake a busy second track for a missing microphone.
            event_type = f"meeting_audio_level:{payload['meetingId']}:{payload['source']}"
        # Reinsert an updated type so dict order reflects the payload's latest
        # generation relative to other state-like event types.
        self._pending_control_payloads.pop(event_type, None)
        self._pending_control_payloads[event_type] = payload
        self._ensure_control_broadcast_task()

    def _discard_summary_preview(self, transcript_id: str) -> None:
        self._pending_control_payloads.pop(f"summary_preview:{transcript_id}", None)

    def _ensure_control_broadcast_task(self) -> None:
        if self._control_broadcast_task is not None and not self._control_broadcast_task.done():
            return
        task = self._loop.create_task(
            self._drain_control_broadcasts(),
            name="control_broadcast",
        )
        self._control_broadcast_task = task
        task.add_done_callback(self._on_control_broadcast_done)

    async def _drain_control_broadcasts(self) -> None:
        while self._pending_control_payloads and not self._shutting_down:
            event_type = next(iter(self._pending_control_payloads))
            payload = self._pending_control_payloads.pop(event_type)
            if payload.get("type") == "transcript_progress":
                record = self._get_history_record(payload["transcriptId"])
                if record is None or not record.media_progress_active:
                    continue
                current = record._media_progress.sample
                if current is None or current.sampled_at != payload["progress"]["sampledAt"]:
                    continue
            elif payload.get("type") == "summary_preview" and not self._summary_running(payload["transcriptId"]):
                continue
            await self.broadcast(payload)

    def _on_control_broadcast_done(self, task: asyncio.Task) -> None:
        if self._control_broadcast_task is task:
            self._control_broadcast_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.debug(f"Control broadcast warning: {exc}")
        if self._pending_control_payloads and not self._shutting_down:
            self._ensure_control_broadcast_task()

    def _set_status(self, status: str, *, session_id: str | None = None) -> None:
        if session_id is not None and session_id != self._session_id:
            return
        self._status = status
        if session_id is None:
            session_id = self._session_id
        payload = status_event(status, self._is_listening, session_id=session_id)
        payload["recordingState"] = self._recording_state_machine.state.value
        payload["transcribing"] = bool(self._live_transcribing_visible)
        payload["micStartPending"] = self._pending_live_mic_start is not None
        payload["nativeCleanupPending"] = self._pending_live_mic_native_cleanup is not None
        payload["inputWarning"] = self._mic_input_warning
        payload["inputWarningCode"] = self._mic_input_warning_code
        payload["inputWarningActions"] = [dict(item) for item in self._mic_input_warning_actions]
        # status changes can happen from non-async callbacks; schedule the broadcast.
        self._loop.call_soon_threadsafe(
            self._enqueue_control_broadcast,
            payload,
        )

    def _set_live_pipeline_status(self, status: str, *, session_id: str | None = None) -> None:
        normalized = str(status or "").strip() or "Stopped"
        if normalized == "Listening" and self._recording_state_machine.state is RecordingState.INITIALIZING:
            normalized = "Preparing microphone..."
        self._set_status(normalized, session_id=session_id)

    def _set_input_warning(
        self,
        message: str,
        *,
        code: str = "",
        actions: list[dict[str, Any]] | None = None,
        session_id: str | None = None,
    ) -> None:
        if session_id is not None and session_id != self._session_id:
            return
        normalized = str(message or "").strip()
        normalized_code = str(code or "").strip()
        normalized_actions = _wa()._normalize_input_warning_actions(actions)
        if (
            normalized == self._mic_input_warning
            and normalized_code == self._mic_input_warning_code
            and normalized_actions == self._mic_input_warning_actions
        ):
            return
        self._mic_input_warning = normalized
        self._mic_input_warning_code = normalized_code
        self._mic_input_warning_actions = [dict(item) for item in normalized_actions]
        if session_id is None:
            session_id = self._session_id
        payload = input_warning_event(
            bool(normalized),
            message=normalized,
            code=normalized_code,
            actions=normalized_actions,
            session_id=session_id,
        )
        self._loop.call_soon_threadsafe(
            self._enqueue_control_broadcast,
            payload,
        )

    def _clear_input_warning_state(self, *, session_id: str | None = None, broadcast: bool = True) -> None:
        if session_id is not None and session_id != self._session_id:
            return
        self._mic_low_level_since = None
        if broadcast:
            self._set_input_warning("", session_id=session_id)
        else:
            self._mic_input_warning = ""
            self._mic_input_warning_code = ""
            self._mic_input_warning_actions = []

    def _update_input_warning(self, rms: float, *, session_id: str | None = None) -> None:
        if session_id is not None and session_id != self._session_id:
            return

        level = max(0.0, float(rms))
        now = _wa().time.monotonic()

        if not self._is_listening:
            self._clear_input_warning_state(session_id=session_id, broadcast=False)
            return

        if level >= self._mic_low_rms_clear_threshold:
            self._mic_low_level_since = None
            if self._mic_input_warning:
                self._set_input_warning("", session_id=session_id)
            return

        if level > self._mic_low_rms_threshold:
            return

        if self._mic_low_level_since is None:
            self._mic_low_level_since = now
            return

        if self._mic_input_warning:
            return

        if now - self._mic_low_level_since >= self._mic_low_rms_warn_after_secs:
            self._set_input_warning(
                "Sehr niedriger Eingangspegel. Bitte Windows-Mikrofonlautstarke und Datenschutzberechtigung prufen.",
                code=_wa()._INPUT_WARNING_CODE_LOW_LEVEL,
                actions=_wa()._input_warning_actions_for_code(_wa()._INPUT_WARNING_CODE_LOW_LEVEL),
                session_id=session_id,
            )

    def _on_audio_level(self, rms: float, *, session_id: str | None = None) -> None:
        if session_id is not None and session_id != self._session_id:
            return
        level = max(0.0, float(rms))
        self._mark_hot_path(session_id or self._session_id, "first_audio_frame")
        if level >= self._mic_low_rms_clear_threshold:
            self._mark_hot_path(session_id or self._session_id, "first_audible_audio_frame")
        self._update_input_warning(level, session_id=session_id)

        has_ws_clients = self._client_count > 0
        if not has_ws_clients and not self._overlay_audio_enabled:
            return

        # Called from the sounddevice callback thread; throttle UI broadcasts to ~60fps.
        now = _wa().time.monotonic()
        if now - self._last_audio_broadcast < (1.0 / 60.0):  # ~60fps
            return
        self._last_audio_broadcast = now
        # Update native overlay waveform only when recording overlay is active
        if self._overlay_audio_enabled:
            _wa().update_overlay_audio(level)
        if not has_ws_clients:
            return
        if session_id is None:
            session_id = self._session_id
        payload = audio_level_event(level, session_id=session_id)
        self._loop.call_soon_threadsafe(
            self._enqueue_audio_broadcast,
            payload,
        )

    def _on_transcription(self, text: str, is_final: bool, *, session_id: str | None = None) -> None:
        if session_id is not None and session_id != self._session_id:
            finishing = self._live_mic_finalizing_records.get(session_id)
            if finishing is None or finishing.step == "Deleting" or self.transcript_was_deleted(session_id):
                return
        _wa().logger.debug(f"Transcription received: final={is_final}, len={len(text) if text else 0}")
        broadcast_text = text
        final_sequence = None
        if is_final and text:
            self._mark_hot_path(session_id or self._session_id, "first_final_token")
            self._mark_hot_path(session_id or self._session_id, "provider_final_received")
            self._mark_hot_path(session_id or self._session_id, "transcript_parsed")
            with self._current_lock:
                # A stop can hand the record to the finalizer during this callback.
                record = self._live_mic_finalizing_records.get(session_id or "") or self._current
                # The record and the injector drop a repeated final. An empty
                # final still clears the live interim text.
                if record and (session_id is None or record.id == session_id):
                    if record.append_final_text(text):
                        record.live_final_sequence += 1
                        final_sequence = record.live_final_sequence
                    else:
                        broadcast_text = ""
            self._emit_workflow_event(
                message="Final transcript chunk received",
                event="pipeline.transcript.final",
                workflow="live_mic",
                stage="transcript_done",
                component="pipeline",
                session_id=session_id or self._session_id,
                record=record,
                provider=self._active_provider,
                outcome="success",
                meta={"chars": len(text or "")},
            )
        if session_id is None:
            session_id = self._session_id
        payload = transcript_event(broadcast_text, bool(is_final), session_id=session_id, final_sequence=final_sequence)
        try:
            self._loop.call_soon_threadsafe(
                self._queue_transcript_broadcast,
                payload,
                bool(is_final),
            )
        except RuntimeError:
            return

    def _queue_transcript_broadcast(self, payload: dict[str, Any], is_final: bool) -> None:
        """Coalesce interim transcript events without dropping final chunks."""
        if self._shutting_down or self._loop.is_closed():
            return
        session_id = payload.get("sessionId")
        if is_final:
            # Finalization can overlap a successor's capture. Only supersede
            # the interim words belonging to this same recording.
            partial = self._pending_transcript_partial
            if partial is not None and partial.get("sessionId") == session_id:
                self._pending_transcript_partial = None
            self._pending_transcript_finals.append(payload)
        elif session_id is None or session_id == self._session_id:
            self._pending_transcript_partial = payload
        else:
            return

        self._ensure_transcript_broadcast_task()

    def _ensure_transcript_broadcast_task(self) -> None:
        if self._shutting_down or self._loop.is_closed():
            return
        if self._transcript_broadcast_task is not None and not self._transcript_broadcast_task.done():
            return
        if not self._pending_transcript_finals and self._pending_transcript_partial is None:
            return
        task = self._loop.create_task(
            self._drain_transcript_broadcasts(),
            name="transcript_broadcast",
        )
        self._transcript_broadcast_task = task
        task.add_done_callback(self._on_transcript_broadcast_done)

    async def _drain_transcript_broadcasts(self) -> None:
        while True:
            if self._pending_transcript_finals:
                payload = self._pending_transcript_finals.popleft()
            elif self._pending_transcript_partial is not None:
                payload = self._pending_transcript_partial
                self._pending_transcript_partial = None
            else:
                return
            await self.broadcast(payload)

    def _on_transcript_broadcast_done(self, task: asyncio.Task) -> None:
        if self._transcript_broadcast_task is task:
            self._transcript_broadcast_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.debug(f"Transcript broadcast failed: {exc}")
        self._ensure_transcript_broadcast_task()

    def _provider_user_error(self, error: Exception | str, *, provider: str | None = None) -> ProviderUserError:
        return provider_user_error(provider or self._active_provider, error)

    @staticmethod
    def _provider_error_event_from_info(
        info: ProviderUserError,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return error_event(
            info.message,
            title=info.title,
            provider=info.provider,
            provider_label=info.provider_label,
            category=info.category.value,
            code=info.code,
            retryable=info.retryable,
            session_id=session_id,
        )

    def _provider_error_event(
        self,
        error: Exception | str,
        *,
        provider: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        info = self._provider_user_error(error, provider=provider)
        return self._provider_error_event_from_info(info, session_id=session_id)

    async def _persist_failed_live_mic_record(self, record: TranscriptRecord, *, step: str, reason: str) -> None:
        """Retain a failed session's recognized speech; the failure belongs in ``step``."""
        record.finish("failed")
        record.step = step
        self._add_to_history(record)
        await self._save_transcript_to_db_async(record)
        await self._broadcast_history_updated(record=record, reason=reason)

    def _on_pipeline_done(
        self, task: asyncio.Task, *, session_id: str | None = None, capture_stopped: asyncio.Event | None = None
    ) -> None:
        if task is not self._pipeline_task:
            # Stop detaches the runner before draining capture. A missing EOS
            # can fail stop before it awaits the runner. Observe its exception
            # without reporting a second failure or touching a new session.
            error = None if task.cancelled() else task.exception()
            if error is not None:
                _wa().logger.debug("Retired live pipeline failed (error_type={})", type(error).__name__)
            return

        failure: ProviderUserError | None = None

        async def _safe_cleanup():
            """Cleanup state with proper lock protection."""
            replay_execution: ProviderReplayExecution | None = None
            ended_record: TranscriptRecord | None = None
            failure_reported = False
            provider_used: str | None = None
            async with self._listening_lock:
                if task is not self._pipeline_task:
                    return
                provider_used = self._active_provider
                # An exception, cancellation and unexpected return share one
                # owner for persistence and the subsequent insertion notice.
                with self._current_lock:
                    if self._current and (session_id is None or self._current.id == session_id):
                        ended_record = self._current
                        self._current = None
                failure_reported = self._recording_state_machine.state is RecordingState.FAILED
                if self._provider_replay_execution is not None and (
                    self._provider_replay_execution.session_id is None
                    or self._provider_replay_execution.session_id == session_id
                ):
                    replay_execution = self._provider_replay_execution
                    self._provider_replay_execution = None
                # The provider may fail before MicrophoneInput is constructed.
                # In that path the pipeline cannot release either controller
                # admission or the temporary capture-first prewarm itself.
                # Keep the completed pipeline registered until its temporary
                # capture-first prewarm is released. Otherwise a new start (or
                # shutdown) can observe an idle controller while the old
                # microphone sidecar is still being cleaned up.
                prewarm_cleanup_confirmed = True
                try:
                    await self._stop_unretained_mic_prewarm(reason="live_mic_pipeline_ended_before_audio_cleanup")
                except Exception as prewarm_cleanup_exc:
                    prewarm_cleanup_confirmed = False
                    _wa().logger.warning(
                        "Temporary microphone prewarm cleanup after pipeline exit failed: {}",
                        type(prewarm_cleanup_exc).__name__,
                    )
                pipeline = self._pipeline
                native_stopped = _wa()._pipeline_native_audio_stop_confirmation(pipeline, pipeline_stop_completed=True)
                claim = _wa()._audio_admission_owner(self).current
                if claim is not None and (claim.owner_kind != "live_mic" or claim.owner_id != session_id):
                    claim = None
                if prewarm_cleanup_confirmed and native_stopped is True:
                    if capture_stopped is not None:
                        capture_stopped.set()
                    if claim is not None:
                        # The producer has stopped. Retain the matching durable
                        # release until the owner clears it, even on failure.
                        self._pending_live_mic_native_cleanup = (claim.owner_id, None)
                else:
                    claim = None
                    if session_id is not None:
                        self._pending_live_mic_native_cleanup = (session_id, pipeline)
                    _wa().logger.error("Persistent native-audio admission retained after unconfirmed pipeline cleanup")
                self._is_listening = False
                self._is_stopping = False
                self._live_transcribing_visible = False
                self._pipeline = None
                self._pipeline_task = None
                self._active_provider = None
                if session_id is None or session_id == self._session_id:
                    self._session_id = None
                # INITIALIZING and RECORDING have no direct IDLE transition.
                # Ignoring that invalid edge left the machine in RECORDING, so
                # the next start could never accept its on_mic_ready callback.
                if self._recording_state_machine.state in {RecordingState.INITIALIZING, RecordingState.RECORDING}:
                    self._set_recording_state(RecordingState.FAILED, context="_on_pipeline_done_cleanup")
                self._set_recording_state(RecordingState.IDLE, context="_on_pipeline_done_cleanup")
                self._clear_hot_path_tracer(session_id)
                if session_id is not None:
                    self._live_mic_injection_predecessors.pop(session_id, None)
                    self._post_processing_session_ids.discard(session_id)
                self._schedule_state_snapshot_broadcast()
            # Never join lease loss under the lock its emergency stop needs.
            if claim is not None:
                try:
                    await _wa()._release_persistent_audio(self, claim)
                except Exception as release_exc:
                    _wa().logger.warning(
                        "Persistent native-audio admission release after pipeline exit failed: {}",
                        type(release_exc).__name__,
                    )
            if replay_execution is not None:
                replay_execution.fail("pipeline_failed")
                await replay_execution.close()
            if self._session_id is None or self._session_id == session_id:
                self._overlay_audio_enabled = False
                if not failure_reported and not self._has_notified_live_mic_failure(session_id):
                    self._hide_recording_overlay_async(session_id=session_id)
                if _wa()._audio_admission_owner(self).current is None and not self._shutting_down:
                    self._resume_idle_mic_prewarm_after_capture()
            if ended_record is not None:
                info = failure or self._provider_user_error(
                    RuntimeError("Live microphone session ended unexpectedly."),
                    provider=provider_used,
                )
                if not failure_reported:
                    self._notify_live_mic_failure_async(
                        session_id=session_id,
                        error_category=info.category.value,
                    )
                    await self.broadcast(self._provider_error_event_from_info(info, session_id=session_id))
                reason = "pipeline_failed" if failure is not None else "pipeline_ended"
                await self._persist_failed_live_mic_record(ended_record, step=info.message, reason=reason)
                await self._report_skipped_dictation_insertion(
                    ended_record, getattr(pipeline, "injection_target_guard", None)
                )

        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # pragma: no cover - runtime dependent
            diagnostics = exception_diagnostics(exc)
            try:
                diagnostics_getter = getattr(self._pipeline, "last_error_diagnostics", None)
                if callable(diagnostics_getter):
                    pipeline_diagnostics = diagnostics_getter()
                    if isinstance(pipeline_diagnostics, dict):
                        diagnostics.update(pipeline_diagnostics)
            except Exception as diagnostics_exc:
                _wa().logger.warning(
                    "Pipeline failure diagnostics unavailable (error_type={})", type(diagnostics_exc).__name__
                )
            _wa().logger.error(
                "Pipeline error (error_type={})",
                type(exc).__name__,
            )
            provider_used = self._active_provider
            self._record_live_mic_provider_failure(session_id, provider_used or "", exc)
            self._live_transcribing_visible = False
            self._set_recording_state(RecordingState.FAILED, context="_on_pipeline_done_error")
            self._set_status("Error", session_id=session_id)
            self._overlay_audio_enabled = False

            failure = self._provider_user_error(exc, provider=provider_used)
            category = failure.category
            microphone_failure = failure.provider == "microphone"
            self._notify_live_mic_failure_async(
                session_id=session_id,
                error_category=category.value,
            )
            error_payload = self._provider_error_event_from_info(failure, session_id=session_id)
            _wa().logger.warning(
                "Pipeline task failure (category={}, error_type={}, code={})",
                category.value,
                type(exc).__name__,
                failure.code or "unknown",
            )
            self._emit_workflow_event(
                message=f"Pipeline task failed: {failure.message}",
                event="pipeline.audio.failed" if microphone_failure else "pipeline.session.failed",
                workflow="live_mic",
                stage="audio_start" if microphone_failure else "pipeline_error",
                level="ERROR",
                component="microphone" if microphone_failure else "pipeline",
                session_id=session_id,
                record=self._current,
                provider=self._active_provider,
                milestone=True,
                outcome="failure",
                error_category=category.value,
                meta={
                    **diagnostics,
                    "provider_error_code": failure.code,
                },
            )

            self._spawn_detached_threadsafe(
                lambda payload=error_payload: self.broadcast(payload),
                name="pipeline_error_broadcast",
            )
        finally:
            # Shutdown may cancel this detached task more than once. Finish
            # native retirement, exact-claim release and failure persistence
            # before propagating cancellation to its supervisor.
            self._spawn_detached_threadsafe(
                lambda: _wa()._await_cleanup_barrier(_safe_cleanup()),
                name="pipeline_completion_cleanup",
            )

    async def _report_skipped_dictation_insertion(self, record: TranscriptRecord, insertion: object) -> None:
        if (
            not isinstance(insertion, DictationInsertion)
            or _wa().Config.DISABLE_TEXT_INJECTION
            or record.step == "Deleting"
            or self.transcript_was_deleted(record.id)
            or not record.content_text().strip()
        ):
            return
        reason = insertion.reason
        if reason is None:
            if insertion.delivered:
                return
            reason = "insertion_unconfirmed" if insertion.target is not None else "target_unavailable"
        # Without this record a missing text left no trace in the log. Both
        # labels are fixed identifiers, never a window, process or transcript.
        emit_event(
            _wa().logger,
            "Dictation was not inserted automatically",
            level="WARNING",
            event="injector.insertion.skipped",
            workflow="live_mic",
            stage="text_injection",
            outcome="skipped",
            error_category=reason,
            meta={"detail": insertion.detail or "unspecified", "partially_delivered": insertion.delivered},
        )
        notify = getattr(self, "_notify_dictation_insertion_skipped", None)
        if callable(notify):
            try:
                notify(reason)
            except Exception:
                _wa().logger.warning("Desktop dictation notice unavailable")
        await self.broadcast(dictation_insertion_skipped_event(record.id, reason))

    async def _inject_live_transcript_text(
        self,
        text: str,
        *,
        record: TranscriptRecord,
        session_id: str | None,
        provider: str | None,
        post_processed: bool,
        provider_replay_execution: ProviderReplayExecution | None = None,
        insertion: DictationInsertion | InjectionTargetGuard | None = None,
    ) -> bool:
        cleaned = (text or "").strip()
        if not cleaned:
            return False

        from src.injector import inject_text_once_async

        def on_text_injected(_text: str) -> None:
            if provider_replay_execution is not None:
                provider_replay_execution.marker("injection_callback_completed")
            self._mark_hot_path(session_id, "first_paste")
            self._emit_hot_path_report_once(session_id)
            self._emit_workflow_event(
                message="Post-processed text injected" if post_processed else "Text injected",
                event="injector.paste.succeeded",
                workflow="live_mic",
                stage="inject_done",
                component="injector",
                session_id=session_id,
                record=record,
                provider=provider,
                milestone=True,
                outcome="success",
                meta={"chars": len(_text or ""), "post_processed": post_processed},
            )

        def on_injection_marker(marker: str, timestamp_ns: int | None = None) -> None:
            if marker in {
                "injection_target_validated",
                "clipboard_set",
                "paste_requested",
                "paste",
            }:
                self._mark_hot_path(session_id, marker, timestamp_ns=timestamp_ns)
                if provider_replay_execution is not None and marker in {
                    "clipboard_set",
                    "paste",
                }:
                    provider_replay_execution.marker(marker)
            elif provider_replay_execution is not None and marker == "target_changed_after_paste":
                provider_replay_execution.fail("target_mismatch")

        return await inject_text_once_async(
            f"{cleaned} ",
            on_injected=on_text_injected,
            on_injection_marker=on_injection_marker,
            target_guard=(
                provider_replay_execution.injection_target_guard
                if provider_replay_execution is not None
                else insertion or DictationInsertion(None)
            ),
            injection_method=("paste" if provider_replay_execution is not None else None),
        )

    def _refresh_live_polishing_connection(self) -> None:
        # OpenRouter forgets a verified key after about a minute, and the next
        # request pays for the lookup. This free request can finish while Azure
        # transcribes. It also opens the socket if a long recording lost it.
        transport = self._provider_http_transport
        if self._shutting_down or not transport.has_room_for_prewarm():
            return
        api_key = _wa().Config.get_api_key("openrouter")
        if api_key and self._uses_openrouter_live_polishing():
            self._spawn_detached(
                transport.prewarm_origin(
                    _OPENROUTER_KEY_URL, provider="openrouter", min_interval_seconds=15.0, api_key=api_key
                ),
                name="live-key-refresh-openrouter",
            )

    def _uses_openrouter_live_polishing(self) -> bool:
        config = _wa().Config
        if not config.POST_PROCESSING_ENABLED or str(config.POST_PROCESSING_ENGINE).strip().lower() != "cloud":
            return False
        try:
            from src.summarization import _is_openrouter_model
        except ImportError:
            # Let the normal polishing path retain the raw draft on failure.
            return False

        return _is_openrouter_model(config.POST_PROCESSING_MODEL or config.DEFAULT_POST_PROCESSING_MODEL)

    async def _post_process_and_inject_live_transcript(
        self,
        record: TranscriptRecord,
        *,
        session_id: str | None,
        provider: str | None,
        provider_replay_execution: ProviderReplayExecution | None = None,
        insertion: DictationInsertion | InjectionTargetGuard | None = None,
    ) -> None:
        raw_text = record.content_text().strip()
        if not raw_text:
            return
        raw_words = len(raw_text.split())

        # Broadcast UI status without blocking the critical-path LLM HTTP request.
        self._spawn_detached(
            self.broadcast(status_event("Post-processing...", False, session_id=session_id)),
            name="live-mic-post-processing-status",
        )
        selected_engine = str(_wa().Config.POST_PROCESSING_ENGINE or "cloud").strip().lower()
        selected_variant = (
            str(_wa().Config.LOCAL_POLISHING_VARIANT or _wa().Config.DEFAULT_LOCAL_POLISHING_VARIANT).strip().lower()
        )
        selected_model = (
            f"local:{selected_variant}"
            if selected_engine == "local"
            else _wa().Config.POST_PROCESSING_MODEL or _wa().Config.DEFAULT_POST_PROCESSING_MODEL
        )
        diagnostic: dict[str, Any] = {
            "apiVersion": _wa()._API_VERSION,
            "createdAt": _wa().datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "sessionIdPrefix": (session_id or "")[:8],
            "transcriptId": str(record.id or ""),
            "provider": provider,
            "engine": selected_engine,
            "model": selected_model,
            "status": "started",
            "rawChars": len(raw_text),
            "rawWords": raw_words,
            "fallbackToRaw": False,
            "postProcessed": False,
        }
        self._mark_hot_path(session_id, "post_processing_started")
        self._emit_workflow_event(
            message="Live mic post-processing started",
            event="post_processing.started",
            workflow="live_mic",
            stage="post_processing",
            component="llm",
            session_id=session_id,
            record=record,
            provider=provider,
            milestone=True,
            outcome="started",
            meta={
                "model": selected_model,
                "raw_chars": len(raw_text),
                "raw_words": raw_words,
            },
        )

        post_processed = False
        processing_diagnostics: dict[str, Any] = {}
        processing_failure: Exception | None = None
        processing_failure_summary = ""
        try:
            from src.post_processing import post_process_live_transcript

            started = _wa().time.monotonic()
            processed_text = await post_process_live_transcript(
                raw_text,
                model=selected_model,
                engine=selected_engine,
                local_polisher=self._local_polisher,
                local_variant=selected_variant,
                diagnostics=processing_diagnostics,
                provider_http_transport=self._provider_http_transport,
            )
            fallback_to_raw = bool(processing_diagnostics.get("fallbackToRaw")) or (
                processing_diagnostics.get("status") == "original_fallback"
            )
            if fallback_to_raw:
                record.replace_content(raw_text)
            elif processed_text.strip():
                record.replace_content(processed_text)
                post_processed = True
            duration_ms = (_wa().time.monotonic() - started) * 1000
            self._mark_hot_path(session_id, "post_processing_done")
            self._mark_hot_path(session_id, "post_processing_completed")
            diagnostic.update(
                {
                    "status": (
                        "original_fallback" if fallback_to_raw else "success" if post_processed else "empty_output"
                    ),
                    "durationMs": processing_diagnostics.get("durationMs", duration_ms),
                    "engine": processing_diagnostics.get("engine", selected_engine),
                    "fallbackToRaw": fallback_to_raw,
                    "deadlineMs": processing_diagnostics.get("deadlineMs"),
                    "fallbackPolicy": processing_diagnostics.get("fallbackPolicy"),
                    "fallbackModel": processing_diagnostics.get("fallbackModel"),
                    "fallbackReason": processing_diagnostics.get("fallbackReason"),
                    "fallbackUsed": processing_diagnostics.get("fallbackUsed"),
                    "configuredFallbackModel": processing_diagnostics.get("configuredFallbackModel"),
                    "maxOutputTokens": processing_diagnostics.get("maxOutputTokens"),
                    "openRouterReasoningEffort": processing_diagnostics.get("openRouterReasoningEffort"),
                    "openRouterSemanticAttemptLimit": processing_diagnostics.get("openRouterSemanticAttemptLimit"),
                    "primaryBypassed": processing_diagnostics.get("primaryBypassed"),
                    "primaryBypassReason": processing_diagnostics.get("primaryBypassReason"),
                    "primaryCircuitCooldownMs": processing_diagnostics.get("primaryCircuitCooldownMs"),
                    "primaryFailureCode": processing_diagnostics.get("primaryFailureCode"),
                    "primaryFailureStatus": processing_diagnostics.get("primaryFailureStatus"),
                    "primaryModel": processing_diagnostics.get("primaryModel"),
                    "promptChars": processing_diagnostics.get("promptChars"),
                    "providerResponseChars": processing_diagnostics.get("providerResponseChars"),
                    "processedChars": len(record.content_text()),
                    "outputChanged": processing_diagnostics.get("outputChanged"),
                    "postProcessed": post_processed,
                    "reasonCodes": processing_diagnostics.get("reasonCodes"),
                    "runtimeBackend": processing_diagnostics.get("runtimeBackend"),
                    "usedModel": processing_diagnostics.get("usedModel"),
                }
            )
            self._emit_workflow_event(
                message="Live mic post-processing completed",
                event="post_processing.completed",
                workflow="live_mic",
                stage="post_processing",
                component="llm",
                session_id=session_id,
                record=record,
                provider=provider,
                milestone=True,
                duration_ms=duration_ms,
                outcome="original_fallback" if fallback_to_raw else "success",
                meta={
                    "engine": selected_engine,
                    "model": selected_model,
                    "raw_chars": len(raw_text),
                    "raw_words": raw_words,
                    "processed_chars": len(record.content_text()),
                    "provider_response_chars": processing_diagnostics.get("providerResponseChars"),
                    "prompt_chars": processing_diagnostics.get("promptChars"),
                    "max_output_tokens": processing_diagnostics.get("maxOutputTokens"),
                    "openrouter_reasoning_effort": processing_diagnostics.get("openRouterReasoningEffort"),
                    "openrouter_semantic_attempt_limit": processing_diagnostics.get("openRouterSemanticAttemptLimit"),
                    "primary_bypassed": processing_diagnostics.get("primaryBypassed"),
                    "primary_bypass_reason": processing_diagnostics.get("primaryBypassReason"),
                    "primary_circuit_cooldown_ms": processing_diagnostics.get("primaryCircuitCooldownMs"),
                    "primary_failure_code": processing_diagnostics.get("primaryFailureCode"),
                    "primary_failure_status": processing_diagnostics.get("primaryFailureStatus"),
                    "deadline_ms": processing_diagnostics.get("deadlineMs"),
                    "fallback_policy": processing_diagnostics.get("fallbackPolicy"),
                    "fallback_model": processing_diagnostics.get("fallbackModel"),
                    "fallback_reason": processing_diagnostics.get("fallbackReason"),
                    "fallback_used": processing_diagnostics.get("fallbackUsed"),
                    "configured_fallback_model": processing_diagnostics.get("configuredFallbackModel"),
                    "output_changed": processing_diagnostics.get("outputChanged"),
                    "fallback_to_raw": fallback_to_raw,
                    "runtime_backend": processing_diagnostics.get("runtimeBackend"),
                    "used_model": processing_diagnostics.get("usedModel"),
                    "reason_codes": processing_diagnostics.get("reasonCodes"),
                },
            )
        except Exception as exc:
            processing_failure = exc
            processing_failure_summary = self._post_processing_error_summary(exc)
            self._mark_hot_path(session_id, "post_processing_failed")
            diagnostic.update(
                {
                    "status": "failure",
                    "engine": selected_engine,
                    "fallbackToRaw": True,
                    "postProcessed": False,
                    "errorType": exc.__class__.__name__,
                    "error": processing_failure_summary,
                    "promptChars": processing_diagnostics.get("promptChars"),
                    "maxOutputTokens": processing_diagnostics.get("maxOutputTokens"),
                    "openRouterReasoningEffort": processing_diagnostics.get("openRouterReasoningEffort"),
                    "openRouterSemanticAttemptLimit": processing_diagnostics.get("openRouterSemanticAttemptLimit"),
                    "primaryBypassed": processing_diagnostics.get("primaryBypassed"),
                    "primaryBypassReason": processing_diagnostics.get("primaryBypassReason"),
                    "primaryCircuitCooldownMs": processing_diagnostics.get("primaryCircuitCooldownMs"),
                    "primaryFailureCode": processing_diagnostics.get("primaryFailureCode"),
                    "primaryFailureStatus": processing_diagnostics.get("primaryFailureStatus"),
                    "deadlineMs": processing_diagnostics.get("deadlineMs"),
                    "fallbackPolicy": processing_diagnostics.get("fallbackPolicy"),
                    "fallbackModel": processing_diagnostics.get("fallbackModel"),
                    "fallbackReason": processing_diagnostics.get("fallbackReason"),
                    "fallbackUsed": processing_diagnostics.get("fallbackUsed"),
                    "configuredFallbackModel": processing_diagnostics.get("configuredFallbackModel"),
                    "durationMs": processing_diagnostics.get("durationMs"),
                    "reasonCodes": processing_diagnostics.get("reasonCodes"),
                    "usedModel": processing_diagnostics.get("usedModel"),
                }
            )
            _wa().logger.warning(
                "Live mic post-processing failed; inserting raw transcript (error_type={}, reason_codes={})",
                exc.__class__.__name__,
                processing_diagnostics.get("reasonCodes"),
            )
        finally:
            self._record_post_processing_diagnostic(diagnostic)

        # Generation may finish out of order. Never insert (even on raw
        # fallback) or validate the destination until our turn to write.
        predecessor = self._live_mic_injection_predecessors.get(session_id or "")
        if predecessor is not None:
            await asyncio.shield(predecessor)
        await self._inject_live_transcript_text(
            record.content_text() or raw_text,
            record=record,
            session_id=session_id,
            provider=provider,
            post_processed=post_processed,
            provider_replay_execution=provider_replay_execution,
            insertion=insertion,
        )
        if session_id is not None:
            # The write has settled. A slow fallback toast or failure-status
            # broadcast still belongs to this finalizer, not its successor.
            self._complete_live_mic_insertion(session_id=session_id)
        fallback_model = str(
            processing_diagnostics.get("fallbackModel") or processing_diagnostics.get("usedModel") or ""
        ).strip()
        if (
            processing_failure is None
            and post_processed
            and bool(processing_diagnostics.get("fallbackUsed"))
            and fallback_model
        ):
            primary_model = str(processing_diagnostics.get("primaryModel") or selected_model).strip()
            fallback_reason = str(
                processing_diagnostics.get("fallbackReason")
                or processing_diagnostics.get("primaryBypassReason")
                or processing_diagnostics.get("primaryFailureCode")
                or ""
            ).strip()
            event_owner = str(session_id or record.id or "live-mic")
            event_id = f"post-processing-fallback:{event_owner}"
            notification_cancel: asyncio.CancelledError | None = None
            try:
                desktop_notification_accepted, notification_cancel = await await_with_delayed_cancellation(
                    _wa().request_post_processing_fallback_notification(
                        primary_model,
                        fallback_model,
                        event_id,
                    )
                )
            except Exception as exc:
                desktop_notification_accepted = False
                _wa().logger.debug("Desktop fallback notification failed: {}", type(exc).__name__)
            fallback_event = post_processing_fallback_used_event(
                event_id,
                primary_model,
                fallback_model,
                desktop_notification_accepted=desktop_notification_accepted,
                reason=fallback_reason,
                primary_failure_status=processing_diagnostics.get("primaryFailureStatus"),
                session_id=session_id,
            )
            self._pending_post_processing_fallback_event = (
                None
                if desktop_notification_accepted
                else (
                    _wa().time.monotonic() + _wa()._POST_PROCESSING_FALLBACK_REPLAY_SECONDS,
                    dict(fallback_event),
                )
            )
            _ignored, broadcast_cancel = await await_with_delayed_cancellation(self.broadcast(fallback_event))
            pending_cancel = notification_cancel or broadcast_cancel
            if pending_cancel is not None:
                raise pending_cancel
        if processing_failure is not None:
            await self.broadcast(
                status_event("Post-processing failed; inserting raw transcript", False, session_id=session_id)
            )
            self._emit_workflow_event(
                message="Live mic post-processing failed; raw transcript retained",
                event="post_processing.failed",
                workflow="live_mic",
                stage="post_processing",
                level="WARNING",
                component="llm",
                session_id=session_id,
                record=record,
                provider=provider,
                milestone=True,
                outcome="failure",
                meta={
                    "model": selected_model,
                    "error": processing_failure_summary,
                    "error_type": processing_failure.__class__.__name__,
                    "raw_chars": len(raw_text),
                    "raw_words": raw_words,
                    "prompt_chars": processing_diagnostics.get("promptChars"),
                    "max_output_tokens": processing_diagnostics.get("maxOutputTokens"),
                    "openrouter_reasoning_effort": processing_diagnostics.get("openRouterReasoningEffort"),
                    "openrouter_semantic_attempt_limit": processing_diagnostics.get("openRouterSemanticAttemptLimit"),
                    "primary_bypassed": processing_diagnostics.get("primaryBypassed"),
                    "primary_bypass_reason": processing_diagnostics.get("primaryBypassReason"),
                    "primary_circuit_cooldown_ms": processing_diagnostics.get("primaryCircuitCooldownMs"),
                    "primary_failure_code": processing_diagnostics.get("primaryFailureCode"),
                    "primary_failure_status": processing_diagnostics.get("primaryFailureStatus"),
                    "deadline_ms": processing_diagnostics.get("deadlineMs"),
                    "fallback_policy": processing_diagnostics.get("fallbackPolicy"),
                    "reason_codes": processing_diagnostics.get("reasonCodes"),
                    "fallback_to_raw": True,
                },
            )

    @staticmethod
    def _history_update_payload_for_record(
        record: TranscriptRecord | None,
        *,
        reason: str = "",
    ) -> dict[str, str]:
        if record is None:
            return {"reason": reason} if reason else {}
        payload: dict[str, str] = {
            "transcriptId": str(record.id or ""),
            "transcriptType": str(record.type or ""),
            "status": str(record.status or ""),
            "step": str(record.step or ""),
            "summaryStatus": str(record.summary_status or ""),
            "updatedAt": str(record.updated_at or ""),
        }
        if reason:
            payload["reason"] = reason
        return {key: value for key, value in payload.items() if value}

    @staticmethod
    def _merge_pending_history_update(
        existing: dict[str, str] | None,
        incoming: dict[str, str],
    ) -> dict[str, str]:
        if not existing:
            return incoming
        existing_id = existing.get("transcriptId", "")
        incoming_id = incoming.get("transcriptId", "")
        if not existing_id:
            return existing
        if not incoming_id:
            return incoming
        if existing_id == incoming_id:
            return incoming
        # One versioned event cannot identify multiple transcript IDs. Emit a
        # generic event so clients invalidate all active detail/list queries.
        return {"reason": "coalesced_multiple_transcripts"}

    async def _broadcast_history_updated(
        self,
        *,
        force: bool = False,
        record: TranscriptRecord | None = None,
        reason: str = "",
    ) -> None:
        """Coalesce progress updates, but identify each committed deletion immediately."""
        if reason == "deleted" and record is not None:
            # Frontends must retire the matching preview and any pending copy.
            # Do not let an unrelated progress update erase the ID or stall its flush.
            pending = self._history_broadcast_pending_payload
            if pending and pending.get("transcriptId") == record.id:
                self._history_broadcast_pending_payload = None
                if self._history_broadcast_handle is not None:
                    self._history_broadcast_handle.cancel()
                    self._history_broadcast_handle = None
            await self.broadcast(
                history_updated_event(transcript_id=record.id, transcript_type=record.type, reason=reason)
            )
            return

        now = _wa().time.monotonic()
        payload = self._history_update_payload_for_record(record, reason=reason)
        if not force and now - self._history_broadcast_last < self._history_broadcast_interval:
            if payload:
                self._history_broadcast_pending_payload = self._merge_pending_history_update(
                    self._history_broadcast_pending_payload,
                    payload,
                )
            if self._history_broadcast_handle is None:
                delay = self._history_broadcast_interval - (now - self._history_broadcast_last)
                self._history_broadcast_handle = self._loop.call_later(
                    delay,
                    lambda: self._spawn_detached(
                        self._broadcast_history_updated(force=True),
                        name="history_broadcast_flush",
                    ),
                )
            return
        self._history_broadcast_last = now
        if self._history_broadcast_handle is not None:
            self._history_broadcast_handle.cancel()
            self._history_broadcast_handle = None
        if self._history_broadcast_pending_payload:
            payload = (
                self._merge_pending_history_update(
                    self._history_broadcast_pending_payload,
                    payload,
                )
                if payload
                else self._history_broadcast_pending_payload
            )
        self._history_broadcast_pending_payload = None
        await self.broadcast(
            history_updated_event(
                transcript_id=payload.get("transcriptId"),
                transcript_type=payload.get("transcriptType"),
                status=payload.get("status"),
                step=payload.get("step"),
                summary_status=payload.get("summaryStatus"),
                updated_at=payload.get("updatedAt"),
                reason=payload.get("reason"),
            )
        )
