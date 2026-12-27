"""Meeting maintenance, settings persistence debounce, mic prewarm/watchdog, and device-change reconnects."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

from src.audio_devices import build_input_endpoint_mappings, input_endpoint_mapping_diagnostics, match_input_endpoint
from src.core.rest_contracts import REST_API_VERSION
from src.core.ws_contracts import meeting_detected_event, meeting_state_event
from src.data.meeting_store_models import meeting_owns_audio
from src.data.transcript_artifact_store import SourceAssetState
from src.device_monitor import get_device_guard_lock, is_default_input_change
from src.meeting_audio_retention import compact_ready_meeting_audio
from src.mic_prewarm import RustAudioPrewarmManager
from src.runtime.cancellation import await_with_delayed_cancellation, to_thread_cancellation_barrier
from src.web_api_meeting_helpers import (
    _commit_meeting_recording,
    _meeting_resume_payload,
    _MeetingCaptureCleanupIncomplete,
    _MeetingCaptureOwnership,
    _MeetingCaptureSetupError,
    _publish_meeting_recording,
    _start_meeting_recorder,
    _update_meeting_capture_metadata,
)

# First retry of a failed idle prewarm. It doubles up to the normal idle check.
_PREWARM_RETRY_SECONDS = 3.0


def _wa() -> Any:
    return sys.modules["src.web_api"]


@dataclass(frozen=True, slots=True)
class _DeviceChangeCapture:
    meeting_id: str
    capture_id: str
    start_ns: int


@dataclass(slots=True)
class _PendingDeviceChange:
    devices: list[dict[str, str]]
    reason: str
    capture: _DeviceChangeCapture | None
    startup: bool


class _WebApiDevicePrewarmMixin:
    """Meeting maintenance, settings persistence debounce, mic prewarm/watchdog, and device-change reconnects."""

    _mic_prewarm: RustAudioPrewarmManager
    _live_mic_start_in_progress_generation: int | None
    _post_recording_prewarm_generation: int = 0
    _pending_device_change: _PendingDeviceChange | None = None

    async def _meeting_maintenance_loop(self) -> None:
        """Run low-frequency retention and connected calendar delta refreshes."""
        retention_due = 0.0
        calendar_backoff_seconds = 15 * 60
        while not self._shutting_down:
            now = _wa().time.monotonic()
            if now >= retention_due:
                await self._resume_pending_transcript_source_purges()
                await self._resume_pending_meeting_pcm_purges()
                await self._prune_discarded_meeting_workspaces()
                await self._prune_expired_meeting_audio()
                retention_due = now + 24 * 60 * 60
            try:
                outlook_status = await self._outlook_calendar.status()
                if outlook_status.get("configured") and outlook_status.get("connected"):
                    async with _wa().ClientSession(timeout=_wa()._OUTBOUND_HTTP_TIMEOUT) as session:
                        await self._outlook_calendar.sync(session)
                    calendar_backoff_seconds = 15 * 60
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await to_thread_cancellation_barrier(self._outlook_calendar.record_sync_error, type(exc).__name__)
                calendar_backoff_seconds = min(6 * 60 * 60, calendar_backoff_seconds * 2)
                _wa().logger.debug("Outlook background delta sync deferred: {}", type(exc).__name__)
            await asyncio.sleep(calendar_backoff_seconds)

    async def _resume_pending_meeting_pcm_purges(self) -> None:
        try:
            meeting_ids = await to_thread_cancellation_barrier(self._meeting_store.ready_meetings_with_audio_mix)
            for meeting_id in meeting_ids:
                task = self._meeting_tasks.get(meeting_id)
                if task is None or task.done():
                    await to_thread_cancellation_barrier(
                        compact_ready_meeting_audio, self._meeting_store, _wa().data_dir() / "meetings", meeting_id
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _wa().logger.warning("Meeting PCM purge recovery warning: {}", type(exc).__name__)

    async def _resume_pending_transcript_source_purges(self) -> None:
        """Finish File/YouTube source deletion after an interrupted two-phase purge."""
        try:
            assets = await to_thread_cancellation_barrier(
                self._transcript_artifacts.list_source_assets_by_state,
                SourceAssetState.PURGE_PENDING,
                purpose="processing_only",
            )
            if not assets:
                return
            root = _wa().data_dir().resolve()
            for asset in assets:
                candidate = (root / Path(asset.relative_path)).resolve()
                try:
                    candidate.relative_to(root)
                except ValueError:
                    _wa().logger.error(
                        "Refusing transcript source purge outside the runtime data root: asset={}",
                        asset.id,
                    )
                    continue
                try:
                    if candidate.is_dir():
                        _wa().logger.error(
                            "Refusing transcript source purge for a directory asset: asset={}",
                            asset.id,
                        )
                        continue
                    candidate.unlink(missing_ok=True)
                    parent = candidate.parent
                    while parent != root:
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
                    await to_thread_cancellation_barrier(
                        self._transcript_artifacts.mark_source_asset_purged,
                        asset.id,
                        expected_version=asset.state_version,
                        tombstone_reason="startup_processing_source_purge_recovered",
                    )
                except Exception as exc:
                    _wa().logger.warning(
                        "Transcript source purge recovery deferred for asset {}: {}",
                        asset.id,
                        type(exc).__name__,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _wa().logger.warning("Transcript source purge recovery warning: {}", type(exc).__name__)

    async def _prune_discarded_meeting_workspaces(self) -> None:
        """Finish a discard interrupted between its DB tombstone and deletion."""
        try:
            meeting_ids = await to_thread_cancellation_barrier(self._meeting_store.discarded_meeting_ids)
            for meeting_id in meeting_ids:
                if not re.fullmatch(r"[0-9a-f]{32}", meeting_id):
                    _wa().logger.error("Refusing to prune a Meeting with an invalid storage ID")
                    continue
                try:
                    meeting_root = self._meeting_discard_workspace_path(meeting_id)
                except ValueError:
                    _wa().logger.error("Refusing to prune a redirected Meeting storage root")
                    continue
                await self._settle_discarded_meeting_workspace(
                    meeting_id,
                    meeting_root=meeting_root,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _wa().logger.exception("Discarded Meeting workspace cleanup failed")

    @staticmethod
    def _meeting_discard_workspace_path(meeting_id: str) -> Path:
        storage_root = _wa().data_dir().resolve()
        meetings_root = (storage_root / "meetings").resolve()
        meeting_root = (meetings_root / meeting_id).resolve()
        if meetings_root.parent != storage_root or meeting_root.parent != meetings_root:
            raise ValueError("Meeting storage path is invalid.")
        return meeting_root

    async def _settle_discarded_meeting_workspace(
        self,
        meeting_id: str,
        *,
        meeting_root: Path,
    ) -> None:
        """Finish the one ordered cleanup sequence behind a durable tombstone."""

        await _wa().remove_tree_if_exists(meeting_root)
        await to_thread_cancellation_barrier(_wa().db.delete_transcript, meeting_id)
        await to_thread_cancellation_barrier(self._meeting_store.delete, meeting_id)
        clear_level_state = getattr(self, "clear_meeting_audio_level_state", None)
        if callable(clear_level_state):
            clear_level_state(meeting_id)

    async def _prune_expired_meeting_audio(self) -> None:
        try:
            meeting_ids = await to_thread_cancellation_barrier(self._meeting_store.expired_audio_meetings)
            root = (_wa().data_dir() / "meetings").resolve()
            for meeting_id in meeting_ids:
                target = (root / meeting_id).resolve()
                if target.parent != root:
                    _wa().logger.warning("Rejected unsafe meeting retention path")
                    continue
                if target.is_dir():
                    await asyncio.to_thread(_wa().shutil.rmtree, target)
                purged_at = _wa().datetime.now(UTC).isoformat()
                await to_thread_cancellation_barrier(
                    self._meeting_store.mark_audio_purged, meeting_id, purged_at=purged_at
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _wa().logger.warning("Meeting audio retention warning: {}", type(exc).__name__)

    def _owns_local_meeting_capture(self) -> bool:
        # A paused Meeting also holds admission. A stale registry entry or
        # claim alone cannot prove that this controller still owns it.
        claim = _wa()._audio_admission_owner(self).current
        if claim is None or claim.owner_kind != "meeting":
            return False
        owner = _wa()._meeting_capture_ownership_registry(self).get(claim.owner_id)
        return (
            owner is not None
            and owner.meeting_id == claim.owner_id
            and not owner.loss_requested
            and not owner.cleanup_complete
        )

    def _local_capture_blocks_meeting_detection(self) -> bool:
        return self._is_listening or self._is_stopping or self._owns_local_meeting_capture()

    async def _meeting_detection_loop(self) -> None:
        last_signature = ""
        while not self._shutting_down:
            if not self._clients:
                self._meeting_detection = None
                self._meeting_detection_wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._meeting_detection_wake.wait(), timeout=60.0)
                continue
            try:
                # Only consult SQLite for other controllers or processing
                # states when no local capture already rules out detection.
                response = None
                if not self._local_capture_blocks_meeting_detection() and (
                    await asyncio.to_thread(self._meeting_store.active) is None
                ):
                    response = await asyncio.to_thread(
                        _wa().call_shell_ipc, "meetingDetectionStatus", {}, timeout_seconds=1.5
                    )
                # Capture can start while the shell is checking the window.
                if response is None or self._local_capture_blocks_meeting_detection():
                    self._meeting_detection = None
                else:
                    payload = response.get("payload") if response.get("success") else {}
                    calendar_event = await asyncio.to_thread(self._outlook_calendar.current_event)
                    detected = isinstance(payload, dict) and (
                        payload.get("detected") is True
                        or (payload.get("candidate") is True and calendar_event is not None)
                    )
                    signature = f"{payload.get('label', '')}:{payload.get('windowHash', '')}" if detected else ""
                    if not signature:
                        if last_signature:
                            self._dismissed_meeting_detections.discard(last_signature)
                        last_signature = ""
                        self._meeting_detection = None
                    else:
                        self._meeting_detection = {
                            "detectionId": hashlib.sha256(signature.encode("utf-8")).hexdigest()[:24],
                            "label": str(payload.get("label") or "Meeting detected"),
                            "source": str(payload.get("source") or "windowAndRenderSession"),
                            "signature": signature,
                            "detectedAt": _wa().datetime.now(UTC).isoformat(),
                            "calendarEvent": calendar_event,
                        }
                        if signature != last_signature and signature not in self._dismissed_meeting_detections:
                            await self.broadcast(
                                meeting_detected_event(
                                    self._meeting_detection["detectionId"],
                                    self._meeting_detection["label"],
                                    source=self._meeting_detection["source"],
                                )
                            )
                        last_signature = signature
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _wa().logger.debug("Meeting detection polling warning: {}", type(exc).__name__)
            await asyncio.sleep(10.0)

    def get_meeting_detection(self) -> dict[str, Any]:
        detection = copy.deepcopy(self._meeting_detection)
        if detection is not None:
            detection.pop("signature", None)
        return {
            "apiVersion": REST_API_VERSION,
            "available": _wa().os.name == "nt" and _wa().shell_ipc_available(),
            "detection": detection,
        }

    def dismiss_meeting_detection(self, detection_id: str) -> bool:
        current = self._meeting_detection
        if current is None or current.get("detectionId") != detection_id:
            return False
        signature = str(current.get("signature") or "")
        if signature:
            self._dismissed_meeting_detections.add(signature)
        self._meeting_detection = None
        return True

    def _cancel_settings_persist_timer(self) -> None:
        if self._settings_persist_handle is not None:
            self._settings_persist_handle.cancel()
            self._settings_persist_handle = None

    def _on_settings_persist_done(self, task: asyncio.Task) -> None:
        if self._settings_persist_task is task:
            self._settings_persist_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.warning(f"Failed to persist debounced settings: {exc}")
            if not self._shutting_down and not self._loop.is_closed():
                self._cancel_settings_persist_timer()
                self._settings_persist_handle = self._loop.call_later(
                    self._settings_persist_retry_seconds,
                    self._start_settings_persist_flush,
                    self._settings_persist_generation,
                )

    def _schedule_settings_persist(self, *, json_only: bool = False) -> None:
        """Debounce settings writes while keeping in-memory settings immediate."""
        if not self._settings_persist_pending:
            self._settings_persist_json_only = bool(json_only)
        elif not json_only:
            # A normal Settings mutation supersedes a pending JSON-only startup
            # migration and must persist both the .env and JSON settings files.
            self._settings_persist_json_only = False
        self._settings_persist_pending = True
        self._settings_persist_generation += 1
        generation = self._settings_persist_generation
        self._cancel_settings_persist_timer()
        if self._settings_persist_debounce_seconds <= 0:
            self._settings_persist_task = self._loop.create_task(self._flush_settings_persist(generation))
            self._settings_persist_task.add_done_callback(self._on_settings_persist_done)
            return
        self._settings_persist_handle = self._loop.call_later(
            self._settings_persist_debounce_seconds,
            self._start_settings_persist_flush,
            generation,
        )

    def _start_settings_persist_flush(self, generation: int | None = None) -> None:
        if generation is not None and generation != self._settings_persist_generation:
            return
        self._settings_persist_handle = None
        if self._loop.is_closed():
            return
        selected_generation = self._settings_persist_generation if generation is None else generation
        self._settings_persist_task = self._loop.create_task(self._flush_settings_persist(selected_generation))
        self._settings_persist_task.add_done_callback(self._on_settings_persist_done)

    async def _flush_settings_persist(self, generation: int | None = None) -> None:
        selected_generation = self._settings_persist_generation if generation is None else generation
        if selected_generation != self._settings_persist_generation:
            return
        self._cancel_settings_persist_timer()
        if not self._settings_persist_pending:
            return
        async with self._settings_persist_lock, self._settings_update_lock:
            # A newer settings mutation may have rescheduled persistence
            # while this task was waiting for either lock. Never let the
            # stale generation write a mid-burst snapshot.
            if selected_generation != self._settings_persist_generation:
                return
            json_only = self._settings_persist_json_only
            self._settings_persist_pending = False
            self._settings_persist_json_only = False
            self._settings_persist_active_json_only = json_only
            try:
                persist = _wa().Config.persist_json_settings if json_only else _wa().Config.persist_settings_files
                await asyncio.to_thread(persist)
            except Exception:
                self._settings_persist_json_only = (
                    self._settings_persist_json_only and json_only if self._settings_persist_pending else json_only
                )
                self._settings_persist_pending = True
                raise
            finally:
                self._settings_persist_active_json_only = False

    def _flush_settings_persist_sync(self) -> None:
        self._cancel_settings_persist_timer()
        persist_in_flight = self._settings_persist_task is not None and not self._settings_persist_task.done()
        if not self._settings_persist_pending and not persist_in_flight:
            return
        json_only = (
            self._settings_persist_json_only
            if self._settings_persist_pending
            else self._settings_persist_active_json_only
        )
        self._settings_persist_pending = False
        self._settings_persist_json_only = False
        try:
            persist = _wa().Config.persist_json_settings if json_only else _wa().Config.persist_settings_files
            persist()
        except Exception:
            self._settings_persist_json_only = json_only
            self._settings_persist_pending = True
            raise

    def _on_mic_prewarm_done(self, task: asyncio.Task) -> None:
        if self._mic_prewarm_task is task:
            self._mic_prewarm_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.debug(f"Mic prewarm task warning: {exc}")
        self._start_mic_watchdog()

    def _cancel_post_recording_mic_prewarm_timer(self) -> None:
        # A timer that already fired may still have work in the executor.
        self._post_recording_prewarm_generation += 1
        if self._mic_post_recording_prewarm_handle is not None:
            self._mic_post_recording_prewarm_handle.cancel()
            self._mic_post_recording_prewarm_handle = None

    def _post_recording_mic_prewarm_seconds(self) -> float:
        if _wa().Config.MIC_ALWAYS_ON or getattr(self._mic_prewarm, "webcam_mic", False) is True:
            return 0.0
        try:
            return max(
                0.0,
                min(
                    600.0,
                    float(getattr(_wa().Config, "MIC_POST_RECORDING_PREWARM_SECONDS", 0.0) or 0.0),
                ),
            )
        except Exception:
            return 0.0

    def _schedule_post_recording_mic_prewarm_expiry(self, seconds: float) -> None:
        self._cancel_post_recording_mic_prewarm_timer()
        if seconds <= 0 or _wa().Config.MIC_ALWAYS_ON or self._loop.is_closed():
            return
        self._mic_post_recording_prewarm_handle = self._loop.call_later(
            seconds,
            self._expire_post_recording_mic_prewarm,
        )

    def _idle_mic_prewarm_worker(
        self, operation: Callable[..., Any], *, expiring: bool = False, **kwargs: Any
    ) -> Callable[[], Any]:
        """A queued worker cannot resume or expire a later dictation's input."""
        manager = self._mic_prewarm
        generation = self._live_mic_start_generation
        retention = self._post_recording_prewarm_generation
        temporary = expiring or bool(kwargs.get("temporary"))

        def current() -> bool:
            if temporary and self._post_recording_prewarm_generation != retention:
                return False
            # A preflight can still be rejected. Until a validated start
            # cancels the timer, the old temporary input must expire on time.
            if not expiring and (
                self._live_mic_start_generation != generation or self._live_mic_start_in_progress_generation is not None
            ):
                return False
            return (
                self._mic_prewarm is manager
                and self._pending_live_mic_native_cleanup is None
                and not self._is_listening
                and not self._is_stopping
                and not self._shutting_down
            )

        # Recheck at dispatch and inside the manager's state lock. No lock is
        # held by the event loop while waiting for the executor or native IPC.
        if callable(bind := getattr(manager, "idle_work_guard", None)):
            kwargs["idle_guard"] = bind(current, expiring=expiring)

        def run() -> Any:
            return operation(**kwargs) if current() else False

        return run

    def _expire_post_recording_mic_prewarm(self) -> None:
        # A resume still queued when its deadline elapsed must never open a
        # microphone without a timer. Its native in-flight start is guarded too.
        self._post_recording_prewarm_generation += 1
        self._mic_post_recording_prewarm_handle = None
        if _wa().Config.MIC_ALWAYS_ON or self._is_listening or self._is_stopping:
            return
        if self._loop.is_closed() or not self._loop.is_running():
            return
        # A previous dictation's overdue worker is bound to its old lease.
        # Keep each worker supervised without letting it suppress this deadline.
        stop_temporary_prewarm = self._idle_mic_prewarm_worker(
            self._mic_prewarm.stop, reason="post_recording_idle_expired", expiring=True
        )
        task = self._spawn_detached(
            asyncio.to_thread(stop_temporary_prewarm),
            name="mic_post_recording_prewarm_expire",
        )
        if task is not None:
            self._mic_post_recording_prewarm_stop_task = task
            task.add_done_callback(self._on_post_recording_mic_prewarm_stop_done)

    def _on_post_recording_mic_prewarm_stop_done(self, task: asyncio.Future[Any]) -> None:
        if self._mic_post_recording_prewarm_stop_task is task:
            self._mic_post_recording_prewarm_stop_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.debug(f"Post-recording mic prewarm expiry warning: {exc}")
        self._stop_mic_watchdog_if_idle()

    def _schedule_idle_mic_prewarm(self, *, temporary: bool = False) -> None:
        if self._loop.is_closed() or getattr(self, "_pending_live_mic_native_cleanup", None) is not None:
            return
        if not self._loop.is_running():
            return
        if not _wa().Config.MIC_ALWAYS_ON and not temporary and not self._mic_prewarm.is_active:
            return
        if self._mic_prewarm_task is not None and not self._mic_prewarm_task.done():
            return

        sync_idle_prewarm = self._idle_mic_prewarm_worker(
            self._mic_prewarm.resume_after_active_capture, temporary=temporary
        )
        self._mic_prewarm_task = self._loop.create_task(
            asyncio.to_thread(sync_idle_prewarm),
            name="mic_prewarm_sync",
        )
        self._mic_prewarm_task.add_done_callback(self._on_mic_prewarm_done)

    def _start_mic_watchdog(self) -> None:
        if self._mic_watchdog_interval_seconds <= 0:
            return
        if not _wa().Config.MIC_ALWAYS_ON and not self._is_listening and not self._mic_prewarm.is_active:
            return
        if self._loop.is_closed() or not self._loop.is_running():
            return
        if self._mic_watchdog_task is not None and not self._mic_watchdog_task.done():
            # It may be in its long idle sleep. A recording needs the short one,
            # and so does a prewarm that has just failed.
            self._mic_prewarm_retries = 0
            self._mic_watchdog_wake.set()
            return
        self._mic_prewarm_retries = 0
        self._mic_watchdog_task = self._loop.create_task(
            self._mic_watchdog_loop(),
            name="mic_watchdog",
        )

    def _stop_mic_watchdog_if_idle(self) -> None:
        if _wa().Config.MIC_ALWAYS_ON or self._is_listening or self._is_stopping or self._mic_prewarm.is_active:
            return
        if self._mic_watchdog_task is None:
            return
        self._mic_watchdog_task.cancel()
        self._mic_watchdog_task = None

    async def _mic_watchdog_loop(self) -> None:
        try:
            while True:
                interval = self._mic_watchdog_interval_seconds
                if not self._is_listening and not self._is_stopping and interval >= 1.0:
                    interval = max(60.0, interval)
                    if self._idle_prewarm_missing():
                        # A device that has just appeared or woken up can need
                        # longer than one start may take. It is usually ready
                        # seconds later, and the next dictation should not wait.
                        interval = min(interval, _PREWARM_RETRY_SECONDS * 2**self._mic_prewarm_retries)
                        self._mic_prewarm_retries = min(5, self._mic_prewarm_retries + 1)
                    else:
                        self._mic_prewarm_retries = 0
                self._mic_watchdog_wake.clear()
                try:
                    await asyncio.wait_for(self._mic_watchdog_wake.wait(), timeout=interval)
                    continue
                except TimeoutError:
                    pass
                try:
                    await self._run_mic_watchdog_check()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    now = _wa().time.monotonic()
                    if now - self._last_mic_watchdog_warning_at >= 15.0:
                        self._last_mic_watchdog_warning_at = now
                        _wa().logger.warning(
                            "Mic watchdog check failed (error_type={})",
                            type(exc).__name__,
                        )
                    else:
                        _wa().logger.debug(
                            "Mic watchdog check failed (error_type={})",
                            type(exc).__name__,
                        )
        except asyncio.CancelledError:
            return

    def _active_audio_diagnostics(self) -> dict[str, Any] | None:
        pipeline = self._pipeline
        snapshot = getattr(pipeline, "audio_diagnostics", None)
        if not callable(snapshot):
            return None
        try:
            return snapshot()
        except Exception as exc:
            return {"available": False, "errorType": type(exc).__name__}

    def _rust_native_endpoint_inventory_diagnostics(self) -> dict[str, Any]:
        diagnostics: dict[str, Any] = {
            "requested": True,
            "shellIpcAvailable": _wa().shell_ipc_available(),
        }
        if not _wa().shell_ipc_available():
            diagnostics.update({"available": False, "reason": "shellIpcUnavailable"})
            return diagnostics
        response = _wa().call_shell_ipc("audioEndpointInventory", {}, timeout_seconds=2.0)
        response_payload = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(response_payload, dict):
            response_payload = {}
        diagnostics.update(response_payload)
        diagnostics.update(
            {
                "ipcSuccess": bool(response.get("success")) if isinstance(response, dict) else False,
                "responseErrorCode": response.get("errorCode") if isinstance(response, dict) else "invalidResponse",
                "responseFallbackReason": response.get("fallbackReason") if isinstance(response, dict) else None,
            }
        )
        if not diagnostics.get("available"):
            diagnostics.setdefault(
                "reason",
                diagnostics.get("responseErrorCode") or "nativeEndpointInventoryUnavailable",
            )
        return diagnostics

    def _native_device_event_status_diagnostics(self) -> dict[str, Any]:
        diagnostics: dict[str, Any] = {
            "requested": True,
            "shellIpcAvailable": _wa().shell_ipc_available(),
        }
        if not _wa().shell_ipc_available():
            diagnostics.update({"available": False, "reason": "shellIpcUnavailable"})
            return diagnostics
        response = _wa().call_shell_ipc("nativeDeviceEventsStatus", {}, timeout_seconds=2.0)
        response_payload = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(response_payload, dict):
            response_payload = {}
        diagnostics.update(response_payload)
        diagnostics.update(
            {
                "ipcSuccess": bool(response.get("success")) if isinstance(response, dict) else False,
                "responseErrorCode": response.get("errorCode") if isinstance(response, dict) else "invalidResponse",
                "responseFallbackReason": response.get("fallbackReason") if isinstance(response, dict) else None,
            }
        )
        if not diagnostics.get("available"):
            diagnostics.setdefault(
                "reason",
                diagnostics.get("responseErrorCode") or "nativeDeviceEventsUnavailable",
            )
        return diagnostics

    def _native_endpoint_mapping_diagnostics(
        self,
        rust_inventory: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            import sounddevice as sd  # type: ignore
        except Exception as exc:
            return {
                "available": False,
                "reason": "sounddeviceUnavailable",
                "errorType": type(exc).__name__,
            }

        sample_rate = int(getattr(_wa().Config, "SAMPLE_RATE", 16000) or 16000)
        channels = max(1, int(getattr(_wa().Config, "CHANNELS", 1) or 1))
        try:
            native_endpoints: list[dict[str, Any]]
            inventory_source = "portaudio-only"
            rust_endpoints = self._native_endpoints_from_rust_inventory(rust_inventory)
            if rust_endpoints:
                native_endpoints = rust_endpoints
                inventory_source = "rust-wasapi"
            else:
                native_endpoints = _wa().collect_native_capture_endpoint_inventory()
                if native_endpoints:
                    inventory_source = "pycaw"
            with get_device_guard_lock():
                diagnostics = input_endpoint_mapping_diagnostics(
                    sd,
                    favorite_name=str(getattr(_wa().Config, "FAVORITE_MIC", "") or ""),
                    native_endpoints=native_endpoints,
                    sample_rate=sample_rate,
                    channels=channels,
                )
            diagnostics["source"] = inventory_source
            diagnostics["rustInventoryAvailable"] = bool(
                isinstance(rust_inventory, dict) and rust_inventory.get("available")
            )
            return diagnostics
        except Exception as exc:
            return {
                "available": False,
                "reason": "mappingFailed",
                "errorType": type(exc).__name__,
            }

    @staticmethod
    def _native_endpoints_from_rust_inventory(
        rust_inventory: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        endpoints = (
            rust_inventory.get("endpoints")
            if isinstance(rust_inventory, dict) and rust_inventory.get("available")
            else None
        )
        if not isinstance(endpoints, list):
            return []
        return [endpoint for endpoint in endpoints if isinstance(endpoint, dict)]

    def _rust_audio_probe_diagnostics(
        self,
        rust_inventory: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        requested = _wa()._rust_audio_probe_requested()
        diagnostics: dict[str, Any] = {
            "requested": requested,
            "shellIpcAvailable": _wa().shell_ipc_available(),
        }
        if not requested:
            diagnostics.update({"available": False, "reason": "notRequested"})
            return diagnostics
        if not _wa().shell_ipc_available():
            diagnostics.update({"available": False, "reason": "shellIpcUnavailable"})
            return diagnostics

        sample_rate = int(getattr(_wa().Config, "SAMPLE_RATE", 16000) or 16000)
        channels = max(1, int(getattr(_wa().Config, "CHANNELS", 1) or 1))
        payload = {
            "sampleRate": sample_rate,
            "channels": channels,
            "blockSize": max(64, int(getattr(_wa().Config, "MIC_BLOCK_SIZE", 512) or 512)),
            **self._rust_audio_probe_device_selection_payload(
                sample_rate=sample_rate,
                channels=channels,
                rust_inventory=rust_inventory,
            ),
        }
        response = _wa().call_shell_ipc("audioProbe", payload, timeout_seconds=2.0)
        response_payload = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(response_payload, dict):
            response_payload = {}
        diagnostics.update(response_payload)
        diagnostics.update(
            {
                "ipcSuccess": bool(response.get("success")) if isinstance(response, dict) else False,
                "responseErrorCode": response.get("errorCode") if isinstance(response, dict) else "invalidResponse",
                "responseFallbackReason": response.get("fallbackReason") if isinstance(response, dict) else None,
            }
        )
        if not diagnostics.get("available"):
            diagnostics.setdefault("reason", diagnostics.get("responseErrorCode") or "probeUnavailable")
        return diagnostics

    def _rust_audio_probe_device_selection_payload(
        self,
        *,
        sample_rate: int,
        channels: int,
        rust_inventory: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        device_preference = str(getattr(_wa().Config, "MIC_DEVICE", "default") or "default").strip() or "default"
        favorite_mic = str(getattr(_wa().Config, "FAVORITE_MIC", "") or "").strip()
        payload: dict[str, Any] = {
            "devicePreference": device_preference,
            "portAudioLabel": "",
            "nativeEndpointIdHash": None,
            "nativeEndpointMatchReason": "notResolved",
            "nativeEndpointInventorySource": "notNeeded",
            "rustInventoryAvailable": bool(isinstance(rust_inventory, dict) and rust_inventory.get("available")),
        }
        if device_preference in {"default", "None"} and not favorite_mic:
            payload["nativeEndpointMatchReason"] = "windowsDefaultEndpoint"
            return payload
        try:
            import sounddevice as sd  # type: ignore

            native_endpoints = self._native_endpoints_from_rust_inventory(rust_inventory)
            inventory_source = "rust-wasapi" if native_endpoints else "unavailable"
            if not native_endpoints:
                native_endpoints = _wa().collect_native_capture_endpoint_inventory()
                if native_endpoints:
                    inventory_source = "pycaw"
            with get_device_guard_lock():
                mappings = build_input_endpoint_mappings(
                    sd,
                    favorite_name=str(getattr(_wa().Config, "FAVORITE_MIC", "") or ""),
                    native_endpoints=native_endpoints,
                    sample_rate=sample_rate,
                    channels=channels,
                )
            match = match_input_endpoint(mappings, device_preference)

            if match is None:
                payload["nativeEndpointMatchReason"] = (
                    "nativeEndpointNotFound" if native_endpoints else "nativeInventoryUnavailable"
                )
                payload["nativeEndpointInventorySource"] = inventory_source
                return payload

            payload.update(
                {
                    "portAudioLabel": match.portaudio_name,
                    "nativeEndpointIdHash": match.native_endpoint_id_hash,
                    "nativeEndpointMatchReason": match.match_reason,
                    "nativeEndpointInventorySource": inventory_source,
                }
            )
            return payload
        except Exception as exc:
            payload["nativeEndpointMatchReason"] = f"mappingFailed:{type(exc).__name__}"
            return payload

    def _prewarm_diagnostics(self) -> dict[str, Any] | None:
        snapshot = getattr(self._mic_prewarm, "diagnostic_snapshot", None)
        if not callable(snapshot):
            return None
        try:
            return snapshot()
        except Exception as exc:
            return {"available": False, "errorType": type(exc).__name__}

    @staticmethod
    def _prewarm_health_restart_count(diagnostics: dict[str, Any] | None) -> int | None:
        if not isinstance(diagnostics, dict):
            return None
        value = diagnostics.get("healthRestartCount")
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return None

    @staticmethod
    def _mic_watchdog_log_summary(
        diagnostics: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Reduce a large watchdog snapshot to human-facing diagnostic facts."""

        if not isinstance(diagnostics, dict):
            return {}
        summary: dict[str, Any] = {}
        engine = diagnostics.get("engine")
        if isinstance(engine, str) and engine.strip():
            summary["engine"] = engine.strip()[:80]

        aliases = {
            "configured": ("configured",),
            "active": ("active", "running"),
            "hasStream": ("hasStream", "streamActive"),
            "lastStartSuccess": ("lastStartSuccess",),
            "lastHealthCheckActive": ("lastHealthCheckActive",),
        }
        for public_key, candidates in aliases.items():
            value = next(
                (
                    diagnostics.get(candidate)
                    for candidate in candidates
                    if isinstance(diagnostics.get(candidate), bool)
                ),
                None,
            )
            if isinstance(value, bool):
                summary[public_key] = value

        numeric_aliases = {
            "restartCount": ("healthRestartCount", "healthRestartThrottleCount"),
            "lastStartDurationMs": ("lastStartDurationMs",),
            "lastHealthResponseMs": ("lastHealthResponseMs",),
        }
        for public_key, candidates in numeric_aliases.items():
            value = next(
                (
                    diagnostics.get(candidate)
                    for candidate in candidates
                    if isinstance(diagnostics.get(candidate), (int, float))
                    and not isinstance(diagnostics.get(candidate), bool)
                ),
                None,
            )
            if isinstance(value, (int, float)):
                summary[public_key] = value
        return summary

    def _log_mic_watchdog_warning(self, message: str, *, diagnostics: dict[str, Any] | None = None) -> None:
        now = _wa().time.monotonic()
        self._last_mic_watchdog_warning_snapshot = {
            "message": str(message or ""),
            "recordedAt": _wa().datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "recordedAtUptimeSeconds": round(max(0.0, now - self._started_at_monotonic), 3),
            "diagnostics": copy.deepcopy(diagnostics) if isinstance(diagnostics, dict) else None,
        }
        summary = self._mic_watchdog_log_summary(diagnostics)
        status_parts: list[str] = []
        if isinstance(summary.get("engine"), str):
            status_parts.append(f"engine={summary['engine']}")
        if isinstance(summary.get("active"), bool):
            status_parts.append(f"active={'yes' if summary['active'] else 'no'}")
        if isinstance(summary.get("hasStream"), bool):
            status_parts.append(f"stream={'yes' if summary['hasStream'] else 'no'}")
        if isinstance(summary.get("restartCount"), (int, float)):
            status_parts.append(f"restarts={summary['restartCount']}")
        compact_message = str(message or "Microphone watchdog warning")
        if status_parts:
            compact_message = f"{compact_message} · {' · '.join(status_parts)}"

        rate_limited = now - self._last_mic_watchdog_warning_at < 15.0
        if not rate_limited:
            self._last_mic_watchdog_warning_at = now
        self._emit_workflow_event(
            message=compact_message,
            event="audio.watchdog.warning",
            workflow="live_mic",
            stage="mic_watchdog",
            level="DEBUG" if rate_limited else "WARNING",
            outcome="rate_limited" if rate_limited else "warning",
            milestone=not rate_limited,
            meta=summary or None,
        )

    def _mic_watchdog_last_warning_diagnostics(self) -> dict[str, Any] | None:
        if not isinstance(self._last_mic_watchdog_warning_snapshot, dict):
            return None
        return copy.deepcopy(self._last_mic_watchdog_warning_snapshot)

    def _idle_prewarm_missing(self) -> bool:
        return (
            bool(_wa().Config.MIC_ALWAYS_ON)
            and not self._mic_prewarm.is_active
            and not self._idle_prewarm_paused_for_meeting()
        )

    def _idle_prewarm_paused_for_meeting(self) -> bool:
        # A pause flag can outlive a cancelled resume.
        return getattr(self._mic_prewarm, "capture_pause_settled", False) is True and (
            self._owns_local_meeting_capture() or getattr(self, "_meeting_device_test_active", False)
        )

    async def _run_mic_watchdog_check(self) -> None:
        if (
            self._is_stopping
            or getattr(self, "_pending_live_mic_native_cleanup", None) is not None
            or getattr(self, "_live_mic_start_in_progress_generation", None) is not None
        ):
            return

        if self._is_listening:
            pipeline = self._pipeline
            ensure = getattr(pipeline, "ensure_audio_health", None)
            if not callable(ensure):
                return
            healthy = await asyncio.to_thread(
                ensure,
                reason="watchdog",
                max_callback_gap_seconds=self._mic_watchdog_callback_gap_seconds,
            )
            if not healthy:
                self._log_mic_watchdog_warning(
                    "Live microphone watchdog could not verify active capture",
                    diagnostics=self._active_audio_diagnostics(),
                )
            return

        if self._idle_prewarm_paused_for_meeting():
            return
        if not _wa().Config.MIC_ALWAYS_ON and not self._mic_prewarm.is_active:
            return

        ensure_idle = getattr(self._mic_prewarm, "ensure_healthy", None)
        if callable(ensure_idle):
            before_diagnostics = self._prewarm_diagnostics()
            before_restart_count = self._prewarm_health_restart_count(before_diagnostics)
            healthy = await asyncio.to_thread(
                ensure_idle,
                reason="watchdog",
                max_callback_gap_seconds=self._mic_watchdog_callback_gap_seconds,
            )
            # Meeting start or a successful stop retry can settle the pause
            # while the idle status request is in flight.
            if not healthy and self._idle_prewarm_paused_for_meeting():
                return
            after_diagnostics = self._prewarm_diagnostics()
            after_restart_count = self._prewarm_health_restart_count(after_diagnostics)
            if not healthy and _wa().Config.MIC_ALWAYS_ON:
                self._log_mic_watchdog_warning(
                    "Idle microphone watchdog could not verify prewarm stream",
                    diagnostics=after_diagnostics,
                )
            elif (
                _wa().Config.MIC_ALWAYS_ON
                and before_restart_count is not None
                and after_restart_count is not None
                and after_restart_count > before_restart_count
            ):
                self._log_mic_watchdog_warning(
                    "Idle microphone watchdog recovered prewarm stream",
                    diagnostics=after_diagnostics,
                )
            return

        if _wa().Config.MIC_ALWAYS_ON:
            await asyncio.to_thread(self._idle_mic_prewarm_worker(self._mic_prewarm.resume_after_active_capture))

    async def _pause_idle_mic_prewarm_for_meeting(self) -> None:
        self._cancel_post_recording_mic_prewarm_timer()
        if not await to_thread_cancellation_barrier(self._mic_prewarm.pause_for_meeting_capture):
            raise _MeetingCaptureSetupError(
                status=503,
                code="meeting_prewarm_stop_unconfirmed",
                message="The microphone is still in use by Live Mic. Please retry the meeting in a moment.",
            )

    def _resume_idle_mic_prewarm_after_meeting(self) -> None:
        if self._mic_prewarm.release_meeting_capture():
            self._resume_idle_mic_prewarm_after_capture()

    async def _pause_idle_mic_prewarm_for_capture(self) -> bool:
        self._cancel_post_recording_mic_prewarm_timer()
        was_active = bool(self._mic_prewarm.is_active)
        result, pending_cancel = await await_with_delayed_cancellation(
            asyncio.to_thread(self._mic_prewarm.pause_for_active_capture)
        )
        if pending_cancel is not None:
            raise pending_cancel
        if isinstance(result, bool):
            return result
        return was_active

    def _resume_idle_mic_prewarm_after_capture(self) -> None:
        if getattr(self, "_pending_live_mic_native_cleanup", None) is not None:
            # Opening another native stream may retire the unconfirmed
            # capture. Only its explicit Stop retry owns that transition.
            return
        if _wa().Config.MIC_ALWAYS_ON:
            self._cancel_post_recording_mic_prewarm_timer()
            self._schedule_idle_mic_prewarm()
            self._stop_mic_watchdog_if_idle()
            return

        seconds = self._post_recording_mic_prewarm_seconds()
        if seconds <= 0:
            if getattr(self._mic_prewarm, "webcam_mic", False) is True:
                self._mic_prewarm.finish_capture_without_prewarm()
            self._cancel_post_recording_mic_prewarm_timer()
            self._stop_mic_watchdog_if_idle()
            return

        self._schedule_post_recording_mic_prewarm_expiry(seconds)
        self._schedule_idle_mic_prewarm(temporary=True)
        self._stop_mic_watchdog_if_idle()

    async def _stop_unretained_mic_prewarm(self, *, reason: str) -> bool:
        """Stop an unconsumed recording buffer or an unretained idle stream.

        A cold-start ring can hold several seconds of this dictation. If
        startup fails before adoption, restart idle policy with a clean ring
        only after the old native producer has acknowledged its stop.
        """

        if getattr(self._mic_prewarm, "requires_capture_cleanup", False) is not True and (
            _wa().Config.MIC_ALWAYS_ON or self._post_recording_mic_prewarm_seconds() > 0
        ):
            return False
        self._cancel_post_recording_mic_prewarm_timer()
        if not self._mic_prewarm.is_active:
            self._stop_mic_watchdog_if_idle()
            return False
        try:
            await _wa()._await_cleanup_barrier(asyncio.to_thread(self._mic_prewarm.stop, reason=reason))
            if self._mic_prewarm.is_active:
                raise RuntimeError("Native microphone prewarm stop was not confirmed")
        finally:
            self._stop_mic_watchdog_if_idle()
        return True

    async def _sync_idle_mic_prewarm_after_settings(
        self,
        *,
        force_route_restart: bool = False,
    ) -> bool:
        if (
            self._live_mic_start_in_progress_generation is not None
            or self._pending_live_mic_native_cleanup is not None
            or (
                (self._is_listening or self._is_stopping)
                and getattr(self._mic_prewarm, "requires_capture_cleanup", False) is True
            )
        ):
            # A user-requested cold-start buffer belongs to this recording. It may
            # already hold the first words. The next idle start uses the new route.
            return False
        if not _wa().Config.MIC_ALWAYS_ON:
            self._cancel_post_recording_mic_prewarm_timer()
            await asyncio.to_thread(self._idle_mic_prewarm_worker(self._mic_prewarm.stop, reason="settings_disabled"))
            self._stop_mic_watchdog_if_idle()
            return False
        active = False
        if (
            force_route_restart
            and not self._is_listening
            and not self._is_stopping
            and not meeting_owns_audio(self._meeting_store.active())
        ):
            # A route change must rebuild the native idle stream immediately.
            # Merely calling resume used to keep the old prewarm ID alive, so
            # the hotkey path had to rediscover/reject it at user-interaction
            # time.
            active = await to_thread_cancellation_barrier(
                self._idle_mic_prewarm_worker(self._mic_prewarm.restart_for_route_change)
            )
            self._start_mic_watchdog()
            return active
        if self._is_listening or self._is_stopping or meeting_owns_audio(self._meeting_store.active()):
            await asyncio.to_thread(self._mic_prewarm.pause_for_active_capture)
        else:
            active = bool(
                await asyncio.to_thread(self._idle_mic_prewarm_worker(self._mic_prewarm.resume_after_active_capture))
            )
        self._start_mic_watchdog()
        return bool(active or self._mic_prewarm.is_active)

    async def _sync_startup_idle_mic_prewarm(
        self,
        *,
        device_refresh_timeout_seconds: float = 3.0,
    ) -> bool:
        """Start persisted Always-on capture after initial device discovery.

        DeviceMonitor intentionally refreshes PortAudio once during startup.
        Starting prewarm before that refresh completes lets the quiesce path
        invalidate the new sidecar session. Wait for the startup callback, with
        a bounded fallback when device discovery fails, then converge once.
        """
        if _wa().Config.MIC_ALWAYS_ON and self._device_monitor_enabled:
            try:
                await asyncio.wait_for(
                    self._device_monitor_startup_ready.wait(),
                    timeout=max(0.01, float(device_refresh_timeout_seconds)),
                )
            except TimeoutError:
                _wa().logger.warning("Initial microphone device refresh timed out; starting idle prewarm anyway")
        if _wa().Config.MIC_ALWAYS_ON and self._mic_prewarm.is_active:
            self._start_mic_watchdog()
            return True
        return await self._sync_idle_mic_prewarm_after_settings()

    @staticmethod
    def _trace_id_for(value: str | None) -> str | None:
        if not value:
            return None
        if value.startswith("tr_"):
            return value
        return f"tr_{value}"

    def _device_change_capture(self) -> _DeviceChangeCapture | None:
        """Snapshot the local producer without querying SQLite on the monitor thread."""
        claim = getattr(self, "_persistent_audio_claim", None)
        if claim is None or claim.owner_kind != "meeting":
            return None
        owner = getattr(self, "_meeting_capture_ownerships", {}).get(claim.owner_id)
        if (
            owner is None
            or owner.meeting_id != claim.owner_id
            or not owner.native_capture_started
            or not owner.capture_id
            or owner.loss_requested
            or owner.cleanup_complete
        ):
            return None
        return _DeviceChangeCapture(claim.owner_id, owner.capture_id, owner.capture_start_ns)

    def _on_devices_changed(self, devices: list[dict[str, str]]) -> None:
        """Bridge device monitor thread callbacks onto the asyncio loop."""
        if self._loop.is_closed():
            return

        change_reason = self._device_monitor.last_devices_changed_reason()
        capture = self._device_change_capture()
        if capture is not None and is_default_input_change(change_reason):
            requested_ns = self._device_monitor.last_default_input_change_ns()
            if requested_ns and requested_ns < capture.start_ns:
                # This producer already opened on the new default. The current
                # inventory is still relevant to explicitly selected devices.
                change_reason = ""
        change = _PendingDeviceChange(
            devices=[dict(device) for device in devices],
            reason=change_reason,
            capture=capture,
            startup=change_reason == "startup" or self._device_monitor.last_change_completed_startup(),
        )

        def enqueue() -> None:
            if self._shutting_down:
                return
            previous = self._pending_device_change
            if previous is not None:
                change.startup |= previous.startup
                if previous.capture == change.capture and is_default_input_change(previous.reason):
                    change.reason = previous.reason
            self._pending_device_change = change
            if self._device_change_task is not None and not self._device_change_task.done():
                return
            task = self._loop.create_task(
                self._drain_device_changes(),
                name="device_change_handler",
            )
            self._device_change_task = task
            task.add_done_callback(self._on_device_change_task_done)

        try:
            self._loop.call_soon_threadsafe(enqueue)
        except Exception as exc:
            _wa().logger.warning(f"Failed to schedule devices-changed handler: {exc}")

    async def _drain_device_changes(self) -> None:
        """Coalesce hotplug bursts and serialize prewarm reconfiguration."""
        while (change := self._pending_device_change) is not None and not self._shutting_down:
            try:
                await self._handle_devices_changed(change.devices, reason=change.reason)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _wa().logger.warning(f"Devices-changed handler failed: {exc}")
            finally:
                if self._pending_device_change is change:
                    self._pending_device_change = None
                if change.startup:
                    if self._pending_device_change is None:
                        self._device_monitor_startup_ready.set()
                    else:
                        self._pending_device_change.startup = True

    def _on_device_change_task_done(self, task: asyncio.Task) -> None:
        if self._device_change_task is task:
            self._device_change_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            _wa().logger.warning(f"Devices-changed task failed: {exc}")

    async def _handle_devices_changed(self, devices: list[dict[str, str]], *, reason: str = "") -> None:
        change = self._pending_device_change
        _wa().invalidate_mic_device_resolution_cache()
        favorite = (getattr(_wa().Config, "FAVORITE_MIC", "") or "").strip()
        favorite_restored = False
        restored_device_id = ""
        restored_device_label = ""
        mic_route_changed = False

        if favorite and favorite != "default":
            favorite_restored, restored_device_id, restored_device_label = _wa().devices_contain_name(devices, favorite)
            if (
                favorite_restored
                and not self._is_listening
                and restored_device_id
                and restored_device_id != _wa().Config.MIC_DEVICE
            ):
                _wa().Config.set_mic_device(restored_device_id)
                mic_route_changed = True
                _wa().logger.info(f"[DeviceMonitor] Favorite mic restored: {restored_device_label}")

        payload: dict[str, Any] = {
            "type": "microphones_updated",
            "devices": devices,
            "favoriteMicRestored": favorite_restored,
            **self.resolve_microphone_state(devices),
        }
        if favorite_restored:
            payload["restoredDeviceId"] = restored_device_id
            payload["restoredDeviceLabel"] = restored_device_label
        await self.broadcast(payload)
        if self._pending_device_change is change and (change is None or change.capture is not None):
            async with _wa()._audio_admission_lock(self):
                await self._apply_meeting_device_change(change, devices, reason=reason)
        if not getattr(self, "_shutting_down", False) and not self._is_listening and not self._is_stopping:
            await self._sync_idle_mic_prewarm_after_settings(force_route_restart=mic_route_changed)

    async def _apply_meeting_device_change(
        self, change: _PendingDeviceChange | None, devices: list[dict[str, str]], *, reason: str
    ) -> None:
        """Under audio admission, act only on the latest inventory for the original producer."""
        meeting = await asyncio.to_thread(self._meeting_store.active)
        if self._pending_device_change is not change or getattr(self, "_shutting_down", False):
            return
        if meeting is None or meeting.get("state") != "recording":
            return
        metadata = meeting.get("captureMetadata", {})
        if change is not None:
            capture = change.capture
            if capture is None or capture != self._device_change_capture():
                return
            if capture.meeting_id != meeting.get("id") or capture.capture_id != metadata.get("captureId"):
                return
        selection = metadata.get("deviceSelection", {})
        if not isinstance(selection, dict):
            return
        requested_id = str(selection.get("microphoneDeviceId", "")).strip()
        explicit_missing = (
            selection.get("microphoneMode") == "explicit"
            and requested_id
            and not any(str(item.get("deviceId", "")) == requested_id for item in devices)
        )
        default_changed = selection.get("microphoneMode") == "default" and is_default_input_change(reason)
        if explicit_missing or default_changed:
            # Events arriving during reconnect must form a fresh batch.
            self._pending_device_change = None
            await self._reconnect_meeting_after_device_change(
                meeting,
                reason="selected-device-removed" if explicit_missing else "default-device-changed",
                auto_resume=default_changed,
            )

    async def _reconnect_meeting_after_device_change(
        self, meeting: dict[str, Any], *, reason: str, auto_resume: bool
    ) -> None:
        meeting_id = str(meeting["id"])
        metadata = dict(meeting.get("captureMetadata", {}))
        meeting_claim = _wa()._meeting_audio_claim(self, meeting_id)
        if meeting_claim is None:
            _wa().logger.error("Meeting device reconnect refused without native-audio ownership")
            return

        registry = _wa()._meeting_capture_ownership_registry(self)
        recorder = self._meeting_recorders.get(meeting_id)
        ownership = registry.get(meeting_id)
        if ownership is None or ownership.cleanup_complete:
            ownership = _MeetingCaptureOwnership(
                failure_state="interrupted",
                meeting_id=meeting_id,
                capture_id=str(metadata.get("captureId") or ""),
                native_capture_started=True,
                recorder=recorder,
                live_transcriber=self._meeting_live_transcribers.get(meeting_id),
                resume_prewarm=True,
            )
            ownership.identity_settled.set()
            registry[meeting_id] = ownership

        pending_cancel: asyncio.CancelledError | None = None
        self.stop_meeting_capture_watchdog(meeting_id)
        pause_started = _wa().datetime.now(UTC)
        offset_ms = 0
        paused: dict[str, Any] | None = None

        async with ownership.setup_lock:
            if ownership.loss_requested:
                return
            prepare_disconnect = getattr(recorder, "prepare_for_expected_disconnect", None)
            cancel_disconnect = getattr(recorder, "cancel_expected_disconnect", None)
            if callable(prepare_disconnect):
                prepare_disconnect()
            try:
                stop_response, stop_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        _wa().call_shell_ipc,
                        "audioMeetingStop",
                        {"meetingId": meeting_id, "captureId": metadata.get("captureId")},
                        timeout_seconds=4.0,
                    )
                )
                pending_cancel = stop_cancel
            except Exception as exc:
                if callable(cancel_disconnect):
                    cancel_disconnect()
                self.start_meeting_capture_watchdog(
                    meeting_id,
                    str(metadata.get("captureId") or ""),
                )
                _wa().logger.warning(
                    "Meeting device reconnect retained capture after stop error: {}",
                    type(exc).__name__,
                )
                return
            if not isinstance(stop_response, dict) or stop_response.get("success") is not True:
                if callable(cancel_disconnect):
                    cancel_disconnect()
                self.start_meeting_capture_watchdog(
                    meeting_id,
                    str(metadata.get("captureId") or ""),
                )
                _wa().logger.error("Meeting device reconnect retained capture after unconfirmed native stop")
                if pending_cancel is not None:
                    raise pending_cancel
                return

            ownership.native_capture_started = False
            ownership.capture_id = ""

            if recorder is not None:
                try:
                    persistence, recorder_cancel = await await_with_delayed_cancellation(
                        asyncio.to_thread(recorder.stop, expected_disconnect=True)
                    )
                    pending_cancel = pending_cancel or recorder_cancel
                except Exception as exc:
                    _wa().logger.error(
                        "Meeting device reconnect retained admission after recorder stop error: {}",
                        type(exc).__name__,
                    )
                    return
                metadata["persistence"] = persistence
                ownership.recorder = None
                if self._meeting_recorders.get(meeting_id) is recorder:
                    self._meeting_recorders.pop(meeting_id, None)

            live = self._meeting_live_transcribers.pop(meeting_id, None)
            if live is not None:
                _ignored, live_cancel = await await_with_delayed_cancellation(live.stop())
                pending_cancel = pending_cancel or live_cancel
            ownership.live_transcriber = None

            offset_ms, offset_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(self._meeting_store.next_audio_offset_ms, meeting_id)
            )
            pending_cancel = pending_cancel or offset_cancel
            metadata["pauseStartedAtMs"] = offset_ms
            metadata["pauseStartedAtUtc"] = pause_started.isoformat()
            metadata["deviceChangeReason"] = reason
            error_message = (
                "The selected microphone disappeared. Choose or reconnect that device before resuming."
                if not auto_resume
                else ""
            )
            paused, pause_cancel = await await_with_delayed_cancellation(
                asyncio.to_thread(
                    self._meeting_store.transition,
                    meeting_id,
                    "paused",
                    error_code="meeting_device_changed" if error_message else "",
                    error_message=error_message,
                    capture_metadata=metadata,
                )
            )
            pending_cancel = pending_cancel or pause_cancel

        assert paused is not None
        await self.broadcast(meeting_state_event(paused))
        if ownership.loss_requested:
            await _wa()._audio_admission_owner(self).note_loss(meeting_claim, reason="superseded")
            if pending_cancel is not None:
                raise pending_cancel
            return
        if pending_cancel is not None:
            raise pending_cancel
        if not auto_resume:
            return

        try:
            async with ownership.setup_lock:
                ownership.check_admission("before Meeting device reconnect")
                response, native_payload, pending_cancel = await ownership.request_native_capture(
                    "audioMeetingResume", _meeting_resume_payload(meeting_id, meeting, metadata)
                )
                if response.get("success") is not True:
                    raise _MeetingCaptureSetupError(
                        status=503,
                        code="meeting_device_reconnect_failed",
                        message=str(response.get("fallbackReason") or "Meeting capture restart failed."),
                    )
                ownership.capture_id, sources = _wa()._validated_meeting_native_capture_payload(native_payload)
                ownership.check_admission("during Meeting device reconnect")
                gap_ms = max(1, round((_wa().datetime.now(UTC) - pause_started).total_seconds() * 1000))
                gap_end_ms = offset_ms + gap_ms
                _ignored, gap_cancel = await await_with_delayed_cancellation(
                    asyncio.to_thread(
                        self._meeting_store.add_audio_gap,
                        meeting_id,
                        source="all",
                        started_at_ms=offset_ms,
                        ended_at_ms=gap_end_ms,
                        reason="default-device-reconnect",
                    )
                )
                pending_cancel = pending_cancel or gap_cancel
                for source in sources:
                    source["timelineOffsetMs"] = gap_end_ms
                callbacks = _start_meeting_recorder(
                    self, ownership, native_payload, sources, operation="reconnect", recorder=recorder
                )

            degraded = await callbacks.attach_preview(
                ownership, meeting, stage="Meeting reconnect", offset_ms=gap_end_ms
            )
            _update_meeting_capture_metadata(
                metadata,
                meeting,
                native_payload,
                offset_ms=gap_end_ms,
                started_at=_wa().datetime.now(UTC).isoformat(),
                degraded=degraded,
            )
            recording, recording_cancel = await _commit_meeting_recording(
                self, ownership, meeting_claim, metadata, stage="Meeting reconnect", degraded=degraded
            )
            pending_cancel = pending_cancel or recording_cancel
            await _publish_meeting_recording(self, meeting_id, ownership.capture_id, recording, degraded=degraded)
            if pending_cancel is not None:
                raise pending_cancel
        except BaseException as exc:
            if ownership.loss_requested:
                await _wa()._audio_admission_owner(self).note_loss(meeting_claim, reason="superseded")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                return
            ownership.failure_state = "interrupted"
            try:
                async with ownership.setup_lock:
                    await _wa()._cleanup_meeting_capture_ownership_barrier(
                        self,
                        ownership,
                        error_code="meeting_device_reconnect_failed",
                        error_message=(
                            f"The default microphone changed and automatic reconnect failed ({type(exc).__name__})."
                        ),
                    )
            except _MeetingCaptureCleanupIncomplete:
                _wa().logger.exception("Meeting device reconnect cleanup remains unconfirmed")
            else:
                await _wa()._release_persistent_audio(self, meeting_claim)
                if registry.get(meeting_id) is ownership:
                    registry.pop(meeting_id, None)
            if isinstance(exc, asyncio.CancelledError):
                raise
