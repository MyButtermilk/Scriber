import asyncio
import importlib
import json as json
import os
import re
import shutil
import signal as signal
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from aiohttp import ClientSession as ClientSession
from aiohttp import ClientTimeout, web
from loguru import logger

from src import database as db
from src.api.app_keys import APP_HTTP_SESSION as APP_HTTP_SESSION
from src.api.http_security import (
    SESSION_TOKEN_ENV,
    SESSION_TOKEN_HEADER,
    SESSION_TOKEN_QUERY,
    attachment_content_disposition,
    configured_session_token,
    is_loopback_bind_host,
    is_loopback_request,
    request_has_valid_session_token,
    request_session_token,
    session_token_required,
    validate_server_bind_security,
)
from src.api.live_mic_routes import LiveMicStartCommand, PushToTalkCommand
from src.api.meeting_import_routes import cleanup_terminal_upload_staging
from src.api.runtime_routes import APP_SHUTDOWN_EVENT as APP_SHUTDOWN_EVENT
from src.api.transcript_routes import CancellationPersistenceUnavailable as CancellationPersistenceUnavailable
from src.audio_devices import collect_native_capture_endpoint_inventory as collect_native_capture_endpoint_inventory
from src.audio_devices import list_unique_input_microphones as list_unique_input_microphones
from src.audio_prepare import prepare_provider_audio_file as prepare_provider_audio_file
from src.config import Config
from src.core.hot_path_tracer import HotPathTracer
from src.core.provider_audio_formats import SPEECHMATICS_BATCH_DEFAULT_BASE_URL as SPEECHMATICS_BATCH_DEFAULT_BASE_URL
from src.core.provider_capabilities import meeting_max_duration_seconds as meeting_max_duration_seconds
from src.core.provider_capabilities import supports_direct_file_upload as supports_direct_file_upload
from src.core.provider_circuit_breaker import ProviderCircuitBreaker
from src.core.rest_contracts import REST_API_VERSION
from src.core.state_machine import RecordingState as RecordingState
from src.core.state_machine import RecordingStateMachine
from src.data.audio_admission_store import AudioAdmissionClaim, AudioAdmissionStore
from src.data.audio_admission_store import AudioAdmissionConflict as AudioAdmissionConflict
from src.data.job_store import JobStore
from src.data.job_store import JobType as JobType
from src.data.latency_metrics_store import LatencyMetricsStore
from src.data.meeting_import_store import MeetingImportStore
from src.data.meeting_store import MeetingNotFound as MeetingNotFound
from src.data.meeting_store import MeetingStore
from src.data.transcript_artifact_store import ArtifactConflict as ArtifactConflict
from src.data.transcript_artifact_store import AttemptState as AttemptState
from src.data.transcript_artifact_store import TranscriptArtifactStore
from src.desktop_notification import request_live_mic_error_notification as request_live_mic_error_notification
from src.desktop_notification import (
    request_post_processing_fallback_notification as request_post_processing_fallback_notification,
)
from src.device_monitor import DeviceMonitor
from src.device_monitor import devices_contain_name as devices_contain_name
from src.local_polishing import LocalPolishing
from src.meeting_capture import MeetingAudioRecorder
from src.meeting_capture import MeetingDeviceLevelProbe as MeetingDeviceLevelProbe
from src.mic_prewarm import RustAudioPrewarmManager
from src.native_overlay import get_overlay as get_overlay
from src.native_overlay import hide_recording_overlay as hide_recording_overlay
from src.native_overlay import show_error_overlay as show_error_overlay
from src.native_overlay import show_initializing_overlay as show_initializing_overlay
from src.native_overlay import show_recording_overlay as show_recording_overlay
from src.native_overlay import show_transcribing_overlay as show_transcribing_overlay
from src.native_overlay import update_overlay_audio as update_overlay_audio
from src.outlook_calendar import OutlookCalendarService
from src.runtime.audio_admission import AudioAdmissionOwner as AudioAdmissionOwner
from src.runtime.cancellation import await_with_delayed_cancellation
from src.runtime.cancellation import remove_tree_if_exists as remove_tree_if_exists
from src.runtime.env_values import env_float, env_int
from src.runtime.media_tools import find_media_tool as find_media_tool
from src.runtime.media_tools import require_media_tool as require_media_tool
from src.runtime.paths import data_dir, downloads_dir
from src.runtime.paths import is_frozen as is_frozen
from src.runtime.paths import logs_dir as logs_dir
from src.runtime.paths import repo_root as repo_root
from src.runtime.provider_dependencies import import_provider_runtime_module as import_provider_runtime_module
from src.runtime.provider_http import ProviderHttpTransport
from src.runtime.provider_replay import ProviderReplayExecution, ProviderReplayRegistry
from src.runtime.provider_replay import ProviderReplayRuntimeGate as ProviderReplayRuntimeGate
from src.runtime.provider_replay import prewarm_azure_mai_replay_validation as prewarm_azure_mai_replay_validation
from src.runtime.provider_router import ProviderRouter
from src.runtime.retry_scheduler import RetryScheduler
from src.runtime.shell_ipc import available as shell_ipc_available
from src.runtime.shell_ipc import call_shell_ipc
from src.runtime.task_supervisor import AsyncTaskSupervisor
from src.speaker_diarization import SherpaOnnxDiarizer
from src.speaker_diarization import diarization_component_installed as diarization_component_installed
from src.speaker_enrollment import VoiceEnrollmentCapture as VoiceEnrollmentCapture
from src.speaker_enrollment import voice_reference_wav as voice_reference_wav
from src.speaker_intelligence import WeSpeakerModel
from src.transcript_artifacts import FrozenTranscriptionRoute
from src.transcript_artifacts import provider_batch_model as provider_batch_model
from src.version import app_version as app_version
from src.web_api_app import (
    create_app as create_app,
)
from src.web_api_device_prewarm import _WebApiDevicePrewarmMixin
from src.web_api_file_media import _WebApiFileMediaMixin
from src.web_api_helpers import (
    _arm_force_process_exit_after_shutdown as _arm_force_process_exit_after_shutdown,
)
from src.web_api_helpers import (
    _audio_diagnostics_have_pipecat_vad_silence as _audio_diagnostics_have_pipecat_vad_silence,
)
from src.web_api_helpers import (
    _audio_diagnostics_indicate_silence as _audio_diagnostics_indicate_silence,
)
from src.web_api_helpers import (
    _audio_engine_feature_flags as _audio_engine_feature_flags,
)
from src.web_api_helpers import (
    _await_cleanup_barrier as _await_cleanup_barrier,
)
from src.web_api_helpers import (
    _backend_loop_exception_handler as _backend_loop_exception_handler,
)
from src.web_api_helpers import (
    _bounded_hint_string as _bounded_hint_string,
)
from src.web_api_helpers import (
    _build_file_upload_limits as _build_file_upload_limits,
)
from src.web_api_helpers import (
    _capture_provider_replay_injection_target as _capture_provider_replay_injection_target,
)
from src.web_api_helpers import (
    _configured_file_upload_provider as _configured_file_upload_provider,
)
from src.web_api_helpers import (
    _DocumentExportGate as _DocumentExportGate,
)
from src.web_api_helpers import (
    _env_flag_enabled as _env_flag_enabled,
)
from src.web_api_helpers import (
    _env_flag_override as _env_flag_override,
)
from src.web_api_helpers import (
    _force_process_exit_after_shutdown_timeout_seconds as _force_process_exit_after_shutdown_timeout_seconds,
)
from src.web_api_helpers import (
    _format_date_label as _format_date_label,
)
from src.web_api_helpers import (
    _format_duration as _format_duration,
)
from src.web_api_helpers import (
    _frontend_dist_candidates as _frontend_dist_candidates,
)
from src.web_api_helpers import (
    _frontend_dist_dir as _frontend_dist_dir,
)
from src.web_api_helpers import (
    _frontend_file_for_request as _frontend_file_for_request,
)
from src.web_api_helpers import (
    _hotkey_to_display as _hotkey_to_display,
)
from src.web_api_helpers import (
    _input_warning_actions_for_code as _input_warning_actions_for_code,
)
from src.web_api_helpers import (
    _is_expected_windows_proactor_disconnect as _is_expected_windows_proactor_disconnect,
)
from src.web_api_helpers import (
    _live_pipeline_uses_async_finalization as _live_pipeline_uses_async_finalization,
)
from src.web_api_helpers import (
    _meeting_device_test_max_duration_ms as _meeting_device_test_max_duration_ms,
)
from src.web_api_helpers import (
    _meeting_live_preview_enabled as _meeting_live_preview_enabled,
)
from src.web_api_helpers import (
    _meeting_llm_model_ready as _meeting_llm_model_ready,
)
from src.web_api_helpers import (
    _meeting_stt_cost_estimate as _meeting_stt_cost_estimate,
)
from src.web_api_helpers import (
    _meeting_transcription_mode as _meeting_transcription_mode,
)
from src.web_api_helpers import (
    _MeetingArtifactDocumentRenderer as _MeetingArtifactDocumentRenderer,
)
from src.web_api_helpers import (
    _native_device_event_feature_flags as _native_device_event_feature_flags,
)
from src.web_api_helpers import (
    _normalize_hotkey_for_backend as _normalize_hotkey_for_backend,
)
from src.web_api_helpers import (
    _normalize_input_warning_actions as _normalize_input_warning_actions,
)
from src.web_api_helpers import (
    _normalize_microphone_refresh_hint as _normalize_microphone_refresh_hint,
)
from src.web_api_helpers import (
    _normalize_upload_provider as _normalize_upload_provider,
)
from src.web_api_helpers import (
    _payload_bool as _payload_bool,
)
from src.web_api_helpers import (
    _pipeline_stop_timeout_error as _pipeline_stop_timeout_error,
)
from src.web_api_helpers import (
    _preview_from_words as _preview_from_words,
)
from src.web_api_helpers import (
    _preview_words as _preview_words,
)
from src.web_api_helpers import (
    _prewarm_models_on_startup as _prewarm_models_on_startup,
)
from src.web_api_helpers import (
    _prewarm_stt_on_startup as _prewarm_stt_on_startup,
)
from src.web_api_helpers import (
    _probe_media_duration_seconds as _probe_media_duration_seconds,
)
from src.web_api_helpers import (
    _provider_readiness_error as _provider_readiness_error,
)
from src.web_api_helpers import (
    _raise_empty_transcript as _raise_empty_transcript,
)
from src.web_api_helpers import (
    _render_transcript_export as _render_transcript_export,
)
from src.web_api_helpers import (
    _render_transcript_export_async as _render_transcript_export_async,
)
from src.web_api_helpers import (
    _request_requires_session_token as _request_requires_session_token,
)
from src.web_api_helpers import (
    _resolved_artifact_duration_label as _resolved_artifact_duration_label,
)
from src.web_api_helpers import (
    _resolved_media_duration_seconds as _resolved_media_duration_seconds,
)
from src.web_api_helpers import (
    _runtime_feature_flags as _runtime_feature_flags,
)
from src.web_api_helpers import (
    _rust_audio_fallback_circuit_diagnostics as _rust_audio_fallback_circuit_diagnostics,
)
from src.web_api_helpers import (
    _rust_audio_probe_requested as _rust_audio_probe_requested,
)
from src.web_api_helpers import (
    _safe_work_directory_component as _safe_work_directory_component,
)
from src.web_api_helpers import (
    _service_label as _service_label,
)
from src.web_api_helpers import (
    _should_force_process_exit_after_shutdown as _should_force_process_exit_after_shutdown,
)
from src.web_api_helpers import (
    _TranscriptDocumentRenderer as _TranscriptDocumentRenderer,
)
from src.web_api_helpers import (
    _TranscriptionValidationError as _TranscriptionValidationError,
)
from src.web_api_helpers import (
    _validate_default_stt_service as _validate_default_stt_service,
)
from src.web_api_helpers import (
    _validate_local_provider_ready as _validate_local_provider_ready,
)
from src.web_api_helpers import (
    _validate_mode as _validate_mode,
)
from src.web_api_helpers import (
    _validate_onnx_selection as _validate_onnx_selection,
)
from src.web_api_helpers import (
    _validate_post_processing_fallback_model as _validate_post_processing_fallback_model,
)
from src.web_api_helpers import (
    _validate_provider_media_duration as _validate_provider_media_duration,
)
from src.web_api_helpers import (
    _validate_provider_ready as _validate_provider_ready,
)
from src.web_api_helpers import (
    _validate_settings_text_lengths as _validate_settings_text_lengths,
)
from src.web_api_helpers import (
    _validate_soniox_mode as _validate_soniox_mode,
)
from src.web_api_helpers import (
    _validate_soniox_region as _validate_soniox_region,
)
from src.web_api_helpers import (
    _validate_summarization_model as _validate_summarization_model,
)
from src.web_api_jobs_recovery import _WebApiJobsRecoveryMixin
from src.web_api_jobs_routes import _WebApiJobsRoutesMixin
from src.web_api_live_mic_control import _WebApiLiveMicControlMixin
from src.web_api_live_mic_start import _WebApiLiveMicStartMixin
from src.web_api_meeting_capture import _WebApiMeetingCaptureMixin
from src.web_api_meeting_helpers import (
    _MEETING_NATIVE_CAPTURE_SOURCES as _MEETING_NATIVE_CAPTURE_SOURCES,
)
from src.web_api_meeting_helpers import (
    _adopt_meeting_live_preview as _adopt_meeting_live_preview,
)
from src.web_api_meeting_helpers import (
    _cleanup_and_release_meeting_capture_barrier as _cleanup_and_release_meeting_capture_barrier,
)
from src.web_api_meeting_helpers import (
    _cleanup_meeting_capture_ownership as _cleanup_meeting_capture_ownership,
)
from src.web_api_meeting_helpers import (
    _cleanup_meeting_capture_ownership_barrier as _cleanup_meeting_capture_ownership_barrier,
)
from src.web_api_meeting_helpers import (
    _live_mic_admission_conflict_info as _live_mic_admission_conflict_info,
)
from src.web_api_meeting_helpers import (
    _live_mic_audio_conflict as _live_mic_audio_conflict,
)
from src.web_api_meeting_helpers import (
    _lossless_meeting_track_ends as _lossless_meeting_track_ends,
)
from src.web_api_meeting_helpers import (
    _mark_meeting_capture_durable_if_owned as _mark_meeting_capture_durable_if_owned,
)
from src.web_api_meeting_helpers import (
    _meeting_audio_asset_is_present as _meeting_audio_asset_is_present,
)
from src.web_api_meeting_helpers import (
    _meeting_audio_loss_handler as _meeting_audio_loss_handler,
)
from src.web_api_meeting_helpers import (
    _meeting_capture_ownership_registry as _meeting_capture_ownership_registry,
)
from src.web_api_meeting_helpers import (
    _meeting_live_preview_metadata as _meeting_live_preview_metadata,
)
from src.web_api_meeting_helpers import (
    _meeting_native_stop_snapshot as _meeting_native_stop_snapshot,
)
from src.web_api_meeting_helpers import (
    _meeting_playback_asset_is_present as _meeting_playback_asset_is_present,
)
from src.web_api_meeting_helpers import (
    _meeting_processing_components as _meeting_processing_components,
)
from src.web_api_meeting_helpers import (
    _meeting_recorder_stop_failure as _meeting_recorder_stop_failure,
)
from src.web_api_meeting_helpers import (
    _meeting_reprocessing_capabilities as _meeting_reprocessing_capabilities,
)
from src.web_api_meeting_helpers import (
    _meeting_retranscription_audio as _meeting_retranscription_audio,
)
from src.web_api_meeting_helpers import (
    _meeting_smart_turn_session_evidence as _meeting_smart_turn_session_evidence,
)
from src.web_api_meeting_helpers import (
    _MeetingCaptureCleanupIncomplete as _MeetingCaptureCleanupIncomplete,
)
from src.web_api_meeting_helpers import (
    _MeetingCaptureOwnership as _MeetingCaptureOwnership,
)
from src.web_api_meeting_helpers import (
    _MeetingCaptureSetupError as _MeetingCaptureSetupError,
)
from src.web_api_meeting_helpers import (
    _MeetingProcessingReservation as _MeetingProcessingReservation,
)
from src.web_api_meeting_helpers import (
    _merge_meeting_live_processing_aggregate as _merge_meeting_live_processing_aggregate,
)
from src.web_api_meeting_helpers import (
    _nonnegative_processing_count as _nonnegative_processing_count,
)
from src.web_api_meeting_helpers import (
    _pipeline_native_audio_stop_confirmation as _pipeline_native_audio_stop_confirmation,
)
from src.web_api_meeting_helpers import (
    _settle_meeting_capture_after_audio_loss as _settle_meeting_capture_after_audio_loss,
)
from src.web_api_meeting_helpers import (
    _speaker_library_runtime_status as _speaker_library_runtime_status,
)
from src.web_api_meeting_helpers import (
    _start_meeting_live_preview_best_effort as _start_meeting_live_preview_best_effort,
)
from src.web_api_meeting_helpers import (
    _validated_meeting_native_capture_payload as _validated_meeting_native_capture_payload,
)
from src.web_api_meeting_helpers import (
    _VoiceCaptureRuntimeAdapter as _VoiceCaptureRuntimeAdapter,
)
from src.web_api_meeting_helpers import (
    _wait_for_voice_enrollment as _wait_for_voice_enrollment,
)
from src.web_api_meeting_ops import _WebApiMeetingOpsMixin
from src.web_api_meeting_session import _WebApiMeetingSessionMixin
from src.web_api_models import (
    _AUDIO_ADMISSION_HEARTBEAT_SECONDS as _AUDIO_ADMISSION_HEARTBEAT_SECONDS,
)
from src.web_api_models import (
    _AUDIO_ADMISSION_TTL_SECONDS as _AUDIO_ADMISSION_TTL_SECONDS,
)
from src.web_api_models import (
    _MEETING_STOP_RESPONSE_TIMEOUT_SECONDS as _MEETING_STOP_RESPONSE_TIMEOUT_SECONDS,
)
from src.web_api_models import (
    _SAFE_PERSISTED_MEETING_ANALYSIS_ERROR_CODES as _SAFE_PERSISTED_MEETING_ANALYSIS_ERROR_CODES,
)
from src.web_api_models import (
    ProviderResultReconciliationRequired as ProviderResultReconciliationRequired,
)
from src.web_api_models import (
    TranscriptPersistenceError as TranscriptPersistenceError,
)
from src.web_api_models import (
    TranscriptRecord as TranscriptRecord,
)
from src.web_api_models import (
    _active_meeting_audio_conflict as _active_meeting_audio_conflict,
)
from src.web_api_models import (
    _audio_admission_lock as _audio_admission_lock,
)
from src.web_api_models import (
    _audio_admission_owner as _audio_admission_owner,
)
from src.web_api_models import (
    _BackgroundCleanupOutcome as _BackgroundCleanupOutcome,
)
from src.web_api_models import (
    _BackgroundJobEnqueueResult as _BackgroundJobEnqueueResult,
)
from src.web_api_models import (
    _claim_persistent_audio as _claim_persistent_audio,
)
from src.web_api_models import (
    _ControllerVoiceEnrollmentAdmission as _ControllerVoiceEnrollmentAdmission,
)
from src.web_api_models import (
    _foreign_persistent_audio_claim as _foreign_persistent_audio_claim,
)
from src.web_api_models import (
    _LiveMicStartAborted as _LiveMicStartAborted,
)
from src.web_api_models import (
    _meeting_analysis_failure_details as _meeting_analysis_failure_details,
)
from src.web_api_models import (
    _meeting_analysis_fallback_status as _meeting_analysis_fallback_status,
)
from src.web_api_models import (
    _meeting_audio_claim as _meeting_audio_claim,
)
from src.web_api_models import (
    _persisted_meeting_analysis_failure_details as _persisted_meeting_analysis_failure_details,
)
from src.web_api_models import (
    _persistent_audio_admission as _persistent_audio_admission,
)
from src.web_api_models import (
    _release_persistent_audio as _release_persistent_audio,
)
from src.web_api_models import (
    _retry_error_after_provider_result as _retry_error_after_provider_result,
)
from src.web_api_models import (
    _retry_meeting_stop_store_operation as _retry_meeting_stop_store_operation,
)
from src.web_api_models import (
    _transfer_persistent_audio_claim as _transfer_persistent_audio_claim,
)
from src.web_api_models import (
    _voice_enrollment_admission as _voice_enrollment_admission,
)
from src.web_api_runtime_diagnostics import _WebApiRuntimeDiagnosticsMixin
from src.web_api_server import (
    _PROVIDER_REPLAY_ROUTE_PREFIX as _PROVIDER_REPLAY_ROUTE_PREFIX,
)
from src.web_api_server import (
    _background_init as _background_init,
)
from src.web_api_server import (
    _group_meeting_audio_endpoints as _group_meeting_audio_endpoints,
)
from src.web_api_server import (
    _LiveMicReplayAdapter as _LiveMicReplayAdapter,
)
from src.web_api_server import (
    _prewarm_stt_service as _prewarm_stt_service,
)
from src.web_api_server import (
    _provider_replay_audio_preparation_snapshot as _provider_replay_audio_preparation_snapshot,
)
from src.web_api_server import (
    _safe_meeting_audio_inventory_reason as _safe_meeting_audio_inventory_reason,
)
from src.web_api_server import (
    _unexpected_api_error_payload as _unexpected_api_error_payload,
)
from src.web_api_server import (
    cors_middleware as cors_middleware,
)
from src.web_api_server import (
    main as main,
)
from src.web_api_server import (
    run_server as run_server,
)
from src.web_api_server import (
    session_token_middleware as session_token_middleware,
)
from src.web_api_settings_transcripts import _WebApiSettingsTranscriptsMixin
from src.web_api_shutdown import _WebApiShutdownMixin
from src.web_api_ws_polishing import _WebApiWsPolishingMixin
from src.web_api_youtube import _WebApiYoutubeMixin
from src.youtube_api import UNSUPPORTED_YOUTUBE_URL_MESSAGE as UNSUPPORTED_YOUTUBE_URL_MESSAGE
from src.youtube_download import download_youtube_audio as download_youtube_audio
from src.youtube_download import download_youtube_transcript as download_youtube_transcript

TranscriptStatus = Literal["completed", "processing", "failed", "recording", "stopped"]
TranscriptType = Literal["mic", "youtube", "file", "meeting"]
SummaryStatus = Literal["idle", "pending", "completed", "failed"]
TranscriptDeleteStatus = Literal["deleted", "not_found", "busy", "persistence_error"]
_TRANSCRIPT_PREVIEW_WORDS = 16
_TRANSCRIPT_PERSIST_RETRY_DELAYS = (0.0, 0.05, 0.2)
_TRANSCRIPT_ARTIFACT_LEASE_TTL_SECONDS = 90.0
_TRANSCRIPT_ARTIFACT_LEASE_HEARTBEAT_SECONDS = 30.0
_TRANSCRIPT_ARTIFACT_LEASE_RETRY_DELAYS_SECONDS = (0.0, 0.1, 0.5)
_MEETING_DEVICE_TEST_DEFAULT_MAX_DURATION_MS = 5_000
_MEETING_DEVICE_TEST_ABSOLUTE_MAX_DURATION_MS = 60 * 1_000

ScriberPipeline: Any | None = None
_invalidate_mic_device_resolution_cache_impl: Callable[[], None] | None = None
_discard_vad_cache_impl: Callable[[], None] | None = None
_pipeline_runtime_import_lock = threading.Lock()
_pipeline_cache_state_lock = threading.Lock()
_pipeline_cache_invalidation_pending = False
_pipeline_vad_cache_discard_pending = False


def _load_scriber_pipeline_runtime() -> Any:
    """Import Pipecat exactly once without constructing session state.

    The import is intentionally separated from construction so the live-mic
    controller can run it on a worker thread while Rust buffers audio. File and
    Meeting callers may continue using the synchronous factory.
    """

    global ScriberPipeline, _invalidate_mic_device_resolution_cache_impl
    global _discard_vad_cache_impl, _pipeline_cache_invalidation_pending
    global _pipeline_vad_cache_discard_pending
    if ScriberPipeline is not None:
        return ScriberPipeline
    with _pipeline_runtime_import_lock:
        if ScriberPipeline is None:
            from src.pipeline import (
                ScriberPipeline as pipeline_class,
            )
            from src.pipeline import (
                _AnalyzerCache,
            )
            from src.pipeline import (
                invalidate_mic_device_resolution_cache as invalidate_cache,
            )

            with _pipeline_cache_state_lock:
                ScriberPipeline = pipeline_class
                _invalidate_mic_device_resolution_cache_impl = invalidate_cache
                _discard_vad_cache_impl = _AnalyzerCache.discard_vad_cache
                invalidate_after_import = _pipeline_cache_invalidation_pending
                _pipeline_cache_invalidation_pending = False
                discard_vad_after_import = _pipeline_vad_cache_discard_pending
                _pipeline_vad_cache_discard_pending = False
            if invalidate_after_import:
                invalidate_cache()
            if discard_vad_after_import:
                try:
                    _AnalyzerCache.discard_vad_cache()
                except Exception:
                    logger.exception("Deferred Silero VAD cache cleanup failed after pipeline import")
    return ScriberPipeline


def _create_scriber_pipeline(*args: Any, **kwargs: Any) -> Any:
    """Load the heavy Pipecat-backed pipeline only when transcription needs it."""
    pipeline_class = _load_scriber_pipeline_runtime()
    return pipeline_class(*args, **kwargs)


async def _create_scriber_pipeline_off_loop(*args: Any, **kwargs: Any) -> Any:
    """Construct a file-backed pipeline without blocking the aiohttp loop.

    A cold Pipecat import takes seconds and a worker submitted through
    ``asyncio.to_thread`` cannot be stopped once it has begun.  Observe that
    worker through its real completion boundary, then clean up the constructed
    but not-yet-started pipeline before delivering a pending cancellation.
    """

    pipeline, pending_cancel = await await_with_delayed_cancellation(
        asyncio.to_thread(_create_scriber_pipeline, *args, **kwargs)
    )
    if pending_cancel is None:
        return pipeline

    stop_pipeline = getattr(pipeline, "stop", None)
    if callable(stop_pipeline):
        try:
            await _await_cleanup_barrier(stop_pipeline())
        except BaseException as cleanup_exc:
            logger.warning(
                "Unstarted pipeline cleanup after cancellation failed: {}",
                type(cleanup_exc).__name__,
            )
    raise pending_cancel


def invalidate_mic_device_resolution_cache() -> None:
    """Invalidate the optional pipeline cache without importing Pipecat.

    DeviceMonitor intentionally emits one startup refresh. Importing the heavy
    pipeline from this event-loop callback made backend health unavailable for
    seconds before transcription was ever requested. If the runtime is still
    cold there is normally no cache yet; recording one pending invalidation also
    closes the narrow race where device settings change during the lazy import.
    """

    global _pipeline_cache_invalidation_pending
    with _pipeline_cache_state_lock:
        invalidate_cache = _invalidate_mic_device_resolution_cache_impl
        if invalidate_cache is None:
            _pipeline_cache_invalidation_pending = True
            return
    invalidate_cache()


def discard_vad_cache_without_importing_pipeline() -> None:
    """Discard an unused Silero analyzer without importing the Pipecat runtime.

    Settings are available before the heavyweight pipeline has ever been
    loaded.  Importing ``src.pipeline`` merely to turn Silero off blocks the
    event loop and, in a damaged frozen runtime, used to turn a harmless
    preference change into an HTTP 500.  Record one pending cleanup while the
    runtime is cold (including while another thread is importing it), then let
    ``_load_scriber_pipeline_runtime`` consume that request atomically.

    Cache cleanup is best-effort lifecycle work.  It must never roll back an
    already persisted user setting.
    """

    global _pipeline_vad_cache_discard_pending
    with _pipeline_cache_state_lock:
        discard_cache = _discard_vad_cache_impl
        if discard_cache is None:
            _pipeline_vad_cache_discard_pending = True
            return
    try:
        discard_cache()
    except Exception:
        logger.exception("Silero VAD cache cleanup failed after Settings update")


_API_VERSION = REST_API_VERSION

_WORKER_VERSION_ENV = "SCRIBER_WORKER_VERSION"

_RUNTIME_MODE_ENV = "SCRIBER_RUNTIME_MODE"

_BACKEND_LAUNCH_KIND_ENV = "SCRIBER_BACKEND_LAUNCH_KIND"

_AUDIO_ENGINE_ENV = "SCRIBER_AUDIO_ENGINE"

_RUST_AUDIO_PROBE_ENV = "SCRIBER_RUST_AUDIO_PROBE"

_LIVE_MIC_ASYNC_STOP_TIMEOUT_ENV = "SCRIBER_LIVE_MIC_ASYNC_STOP_TIMEOUT_SEC"

_LIVE_MIC_SILENT_STOP_TIMEOUT_ENV = "SCRIBER_LIVE_MIC_SILENT_STOP_TIMEOUT_SEC"

_LIVE_MIC_STREAMING_ASYNC_STOP_SERVICES = frozenset({"elevenlabs", "openai"})

_LIVE_MIC_ASYNC_STOP_TIMEOUT_MAX_SECONDS = 600.0

_LIVE_MIC_SILENCE_RMS_THRESHOLD_ENV = "SCRIBER_LIVE_MIC_SILENCE_RMS_THRESHOLD"

_LIVE_MIC_TOGGLE_START_GRACE_ENV = "SCRIBER_LIVE_MIC_TOGGLE_START_GRACE_SEC"

_LIVE_MIC_COLD_START_PREBUFFER_MS_ENV = "SCRIBER_LIVE_MIC_COLD_START_PREBUFFER_MS"

_TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV = "SCRIBER_TAURI_BENCHMARK_HOTKEY_RUN_ID"

_NATIVE_DEVICE_EVENTS_ENV = "SCRIBER_NATIVE_DEVICE_EVENTS"

_SETTINGS_PERSIST_DEBOUNCE_ENV = "SCRIBER_SETTINGS_PERSIST_DEBOUNCE_SEC"

_FORCE_EXIT_AFTER_SHUTDOWN_ENV = "SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN"

_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_ENV = "SCRIBER_FORCE_EXIT_AFTER_SHUTDOWN_TIMEOUT_SEC"

_WEB_HOST_ENV = "SCRIBER_WEB_HOST"

_WEB_PORT_ENV = "SCRIBER_WEB_PORT"

_DISABLE_HOTKEYS_ENV = "SCRIBER_DISABLE_HOTKEYS"

_SESSION_TOKEN_ENV = SESSION_TOKEN_ENV

_FRONTEND_DIST_DIR_ENV = "SCRIBER_FRONTEND_DIST_DIR"

_PRIVATE_NETWORK_ACCESS_REQUEST_HEADER = "Access-Control-Request-Private-Network"

_PRIVATE_NETWORK_ACCESS_ALLOW_HEADER = "Access-Control-Allow-Private-Network"

_RUST_AUDIO_PROTOTYPE_AVAILABLE = False

_AUDIO_DIAGNOSTIC_IMPORTS = (
    "loudness",
    "onnxruntime",
    "pipecat.frames.frames",
    "pipecat.audio.vad.vad_analyzer",
    "pipecat.audio.vad.silero",
    "pipecat.audio.turn.smart_turn.local_smart_turn_v3",
)

_AUDIO_DIAGNOSTIC_IMPORT_CACHE: dict[str, dict[str, Any]] | None = None

_SESSION_TOKEN_HEADER = SESSION_TOKEN_HEADER

_SESSION_TOKEN_QUERY = SESSION_TOKEN_QUERY

_WS_SEND_TIMEOUT_SECONDS = 1.0

_POST_PROCESSING_FALLBACK_REPLAY_SECONDS = 120.0

_OUTBOUND_HTTP_TIMEOUT = ClientTimeout(total=15)

_NATIVE_DEVICE_EVENT_VALUES = {"auto", "0", "1"}

_NATIVE_REFRESH_STRING_LIMIT = 128

_TRANSCRIPT_SEARCH_MAX_CHARS = 500

_TRANSCRIPT_OFFSET_MAX = 1_000_000

_TRANSCRIPT_TYPES = {"", "mic", "file", "youtube", "meeting"}

_SETTINGS_PROMPT_MAX_BYTES = 64 * 1024

_SETTINGS_TEXT_MAX_BYTES = 4 * 1024

_SETTINGS_SECRET_MAX_BYTES = 16 * 1024

_attachment_content_disposition = attachment_content_disposition

_VALID_STT_SERVICES = frozenset(Config.SERVICE_LABELS.keys())

_VALID_MODES = {"toggle", "push_to_talk"}

_VALID_SONIOX_MODES = {"realtime", "async"}

_VALID_DIRECT_SUMMARIZATION_MODEL_PREFIXES = ("gemini-", "gpt-")

_VALID_SUMMARIZATION_MODELS = frozenset(
    {
        "celeris-1",
        "muse-spark-1.3",
        "muse-spark-1.3-contributor",
    }
)

_VALID_ROUTED_OPENROUTER_MODELS = frozenset(Config.POST_PROCESSING_FALLBACK_MODELS)

_CANONICAL_MODEL_SEGMENT = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"

_CANONICAL_PROVIDER_MODEL_RE = re.compile(rf"{_CANONICAL_MODEL_SEGMENT}/{_CANONICAL_MODEL_SEGMENT}")

_INPUT_WARNING_CODE_LOW_LEVEL = "mic_level_very_low"

_SETTINGS_URI_SOUND = "ms-settings:sound"

_SETTINGS_URI_SOUND_INPUT_PROPERTIES = "ms-settings:sound-defaultinputproperties"

_SETTINGS_URI_PRIVACY_MICROPHONE = "ms-settings:privacy-microphone"

_INPUT_WARNING_ACTIONS_BY_CODE: dict[str, tuple[dict[str, str], ...]] = {
    _INPUT_WARNING_CODE_LOW_LEVEL: (
        {
            "id": "open_input_volume",
            "label": "Eingangslautstarke offnen",
            "uri": _SETTINGS_URI_SOUND_INPUT_PROPERTIES,
        },
        {
            "id": "open_microphone_privacy",
            "label": "Mikrofon-Datenschutz prufen",
            "uri": _SETTINGS_URI_PRIVACY_MICROPHONE,
        },
        {
            "id": "open_sound_settings",
            "label": "Sound-Einstellungen offnen",
            "uri": _SETTINGS_URI_SOUND,
        },
    )
}

_MEETING_FIVE_HOUR_ROUTE_REASONS: dict[str, str] = {
    "soniox": "Soniox accepts up to 300 minutes; this route targets that exact five-hour boundary.",
    "soniox_async": "Soniox accepts up to 300 minutes; this route targets that exact five-hour boundary.",
    "assemblyai": "A worst-case five-hour 16-kHz mono track remains below AssemblyAI's upload limit.",
    "deepgram_async": "Deepgram accepts pre-recorded files up to 2 GB, but Scriber's synchronous request is not yet verified for five-hour processing; chunking is still required.",
    "mistral": "The configured Voxtral 3 route accepts up to 30 minutes per request (legacy Voxtral Mini Transcribe 2 supports 3 hours).",
    "mistral_async": "The configured Voxtral 3 route accepts up to 30 minutes per request (legacy Voxtral Mini Transcribe 2 supports 3 hours).",
    "azure_mai": "Scriber transcodes each track to bounded mono 64-kbit/s MP3 before upload.",
    "openrouter_stt": "OpenRouter accepts MP3 uploads, but this route is not yet verified for five-hour processing.",
    "onnx_local": "Local ONNX transcription does not require a cloud file upload.",
    "gladia": "Gladia pre-recorded transcription is limited to 135 minutes per request.",
    "gladia_async": "Gladia pre-recorded transcription is limited to 135 minutes per request.",
    "modulate_async": "Scriber's 64-kbit/s meeting derivative targets up to three hours within Modulate's 100-MB batch limit; five hours are not supported by this route.",
    "gemini_stt": "Gemini 3.5 Transcribe accepts up to 30 minutes when Scriber requests native diarization and word timestamps.",
    "meta_stt_async": "Meta Muse Voice Transcribe accepts recordings up to 10 minutes and 32 MB including multipart overhead; turn timestamps are approximate, not word-level.",
}

_MEETING_FIVE_HOUR_UNSUPPORTED_REASON = (
    "The current whole-track final transcription route is not yet verified for a five-hour source."
)

_MEETING_FINAL_STT_PROVIDERS = frozenset(
    {
        "soniox_async",
        "assemblyai",
        "mistral_async",
        "deepgram_async",
        "gladia_async",
        "smallest_async",
        "speechmatics_async",
        "openai_async",
        "openrouter_stt",
        "gemini_stt",
        "azure_mai",
        "onnx_local",
        "groq",
        "modulate_async",
        "meta_stt_async",
    }
)

_MEETING_TRANSCRIPTION_MODES = frozenset({"live_final", "final_only"})

_MEETING_PRICING_UPDATED_AT = "2026-11-20"

_MEETING_LIVE_SONIOX_USD_PER_TRACK_HOUR = 0.12

_MEETING_FINAL_COSTS: dict[str, dict[str, Any]] = {
    "soniox_async": {
        "perTrackHourUsd": 0.10,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://soniox.com/pricing",
        "estimateKind": "token_estimate",
    },
    "assemblyai": {
        "perTrackHourUsd": 0.21,
        "systemDiarizationHourUsd": 0.02,
        "pricingUrl": "https://www.assemblyai.com/pricing/",
        "estimateKind": "published_hourly",
    },
    "mistral_async": {
        "perTrackHourUsd": 0.24,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://mistral.ai/pricing/api/",
        "estimateKind": "published_minute",
    },
    "deepgram_async": {
        "perTrackHourUsd": 0.26,
        "systemDiarizationHourUsd": 0.12,
        "pricingUrl": "https://deepgram.com/pricing",
        "estimateKind": "published_hourly",
    },
    "gladia_async": {
        "perTrackHourUsd": 0.30,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://support.gladia.io/article/understanding-our-transcription-pricing-pv1atikh8y9c8sw7sudm3rcy",
        "estimateKind": "published_hourly",
    },
    "smallest_async": {
        "perTrackHourUsd": 0.18,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://smallest.ai/pricing",
        "estimateKind": "published_minute",
    },
    "speechmatics_async": {
        "perTrackHourUsd": 0.75,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://www.speechmatics.com/pricing",
        "estimateKind": "published_hourly",
    },
    "openai_async": {
        "perTrackHourUsd": 0.27,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://developers.openai.com/api/docs/models/gpt-transcribe",
        "estimateKind": "token_estimate",
    },
    "openrouter_stt": {
        "perTrackHourUsd": 0.10,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://openrouter.ai/microsoft/mai-transcribe-2.5",
        "estimateKind": "published_hourly",
    },
    "modulate_async": {
        "perTrackHourUsd": 0.03,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://www.modulate.ai/api/speech-to-text",
        "estimateKind": "published_hourly",
    },
    "meta_stt_async": {
        "perTrackHourUsd": 0.18,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://dev.meta.ai/docs/speech-to-text#availability-pricing",
        "estimateKind": "published_hourly",
    },
    "gemini_stt": {
        "perTrackHourUsd": 0.30,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://ai.google.dev/gemini-api/docs/pricing",
        "estimateKind": "published_minute",
    },
    "azure_mai": {
        "perTrackHourUsd": 0.10,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://microsoft.ai/models/mai-transcribe-2-5/",
        "estimateKind": "published_hourly",
    },
    "groq": {
        "perTrackHourUsd": 0.04,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "https://groq.com/pricing",
        "estimateKind": "published_hourly",
    },
    "onnx_local": {
        "perTrackHourUsd": 0.0,
        "systemDiarizationHourUsd": 0.0,
        "pricingUrl": "",
        "estimateKind": "local",
    },
}

_MAX_DELETED_TRANSCRIPT_TOMBSTONES = 4096

_configured_session_token = configured_session_token

_is_loopback_bind_host = is_loopback_bind_host

_validate_server_bind_security = validate_server_bind_security

_request_session_token = request_session_token

_request_has_valid_session_token = request_has_valid_session_token

_session_token_required = session_token_required

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "PodcastService": ("src.podcasts.service", "PodcastService"),
    "PodcastProcessor": ("src.podcasts.processor", "PodcastProcessor"),
    "MeetingFinalizer": ("src.meeting_finalizer", "MeetingFinalizer"),
    "LiveMeetingSegment": ("src.meeting_live_stt", "LiveMeetingSegment"),
    "MeetingLiveTranscriber": ("src.meeting_live_stt", "MeetingLiveTranscriber"),
    "create_meeting_smart_turn_analyzer": ("src.meeting_live_stt", "create_meeting_smart_turn_analyzer"),
}


def _lazy_export(name: str) -> Any:
    if name in globals():
        return globals()[name]
    mod_name, attr_name = _LAZY_EXPORTS[name]
    value = getattr(importlib.import_module(mod_name), attr_name)
    globals()[name] = value
    return value


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        return _lazy_export(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _audio_diagnostic_import_status() -> dict[str, dict[str, Any]]:
    global _AUDIO_DIAGNOSTIC_IMPORT_CACHE
    if _AUDIO_DIAGNOSTIC_IMPORT_CACHE is not None:
        return {name: dict(status) for name, status in _AUDIO_DIAGNOSTIC_IMPORT_CACHE.items()}

    statuses: dict[str, dict[str, Any]] = {}
    for module_name in _AUDIO_DIAGNOSTIC_IMPORTS:
        try:
            spec = importlib.util.find_spec(module_name)
            statuses[module_name] = {"importable": spec is not None, "error": None}
        except Exception as exc:
            statuses[module_name] = {
                "importable": False,
                "errorType": type(exc).__name__,
            }
    _AUDIO_DIAGNOSTIC_IMPORT_CACHE = statuses
    return {name: dict(status) for name, status in statuses.items()}


_is_loopback_request = is_loopback_request


class ScriberWebController(
    _WebApiDevicePrewarmMixin,
    _WebApiJobsRoutesMixin,
    _WebApiJobsRecoveryMixin,
    _WebApiRuntimeDiagnosticsMixin,
    _WebApiWsPolishingMixin,
    _WebApiFileMediaMixin,
    _WebApiYoutubeMixin,
    _WebApiLiveMicStartMixin,
    _WebApiLiveMicControlMixin,
    _WebApiMeetingOpsMixin,
    _WebApiMeetingCaptureMixin,
    _WebApiMeetingSessionMixin,
    _WebApiShutdownMixin,
    _WebApiSettingsTranscriptsMixin,
):
    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        *,
        job_store: JobStore | None = None,
        latency_metrics_store: LatencyMetricsStore | None = None,
        provider_http_transport: ProviderHttpTransport | None = None,
        local_polisher: LocalPolishing | None = None,
    ):
        self._loop = loop
        self._clients: set[web.WebSocketResponse] = set()
        self._clients_lock = asyncio.Lock()
        self._clients_snapshot: tuple[web.WebSocketResponse, ...] = ()
        self._clients_dirty = False
        self._client_count = 0
        self._client_send_locks: dict[web.WebSocketResponse, asyncio.Lock] = {}
        self._audio_broadcast_task: asyncio.Task | None = None
        self._pending_audio_payload: dict[str, Any] | None = None
        self._transcript_broadcast_task: asyncio.Task | None = None
        self._pending_transcript_partial: dict[str, Any] | None = None
        self._pending_transcript_finals: deque[dict[str, Any]] = deque()
        self._control_broadcast_task: asyncio.Task | None = None
        self._pending_control_payloads: dict[str, dict[str, Any]] = {}
        self._device_change_task: asyncio.Task | None = None
        self._pending_device_change_devices: list[dict[str, str]] | None = None
        self._pending_device_change_reason = ""
        self._device_monitor_startup_ready = asyncio.Event()

        self._pipeline: Any | None = None
        self._pipeline_task: asyncio.Task | None = None
        self._provider_replay_execution: ProviderReplayExecution | None = None
        self._ptt_task: asyncio.Task | None = None
        self._toggle_hotkey_poll_task: asyncio.Task | None = None
        self._active_provider: str | None = None
        # Track running file/YouTube transcription tasks by transcript ID
        self._running_tasks: dict[str, asyncio.Task] = {}
        self._summary_tasks: dict[str, asyncio.Task] = {}
        self._summary_reads: set[str] = set()
        self._resume_jobs_lock = asyncio.Lock()
        self._shutting_down = False
        self._job_store = job_store or JobStore()
        # Startup recovery must never sweep a job accepted after the HTTP
        # listener opens. Capture the exact pre-listener RUNNING set while the
        # controller is constructed and use it as an immutable recovery
        # allowlist later in background initialization.
        self._startup_running_job_ids = frozenset(self._job_store.list_running_job_ids())
        self._job_ids_by_transcript: dict[str, str] = {}
        self._uncertain_job_commits: dict[str, str] = {}
        self._uncertain_job_reconcile_attempts: dict[str, int] = {}
        self._terminal_projection_scan_cursor: tuple[str, str] | None = None
        self._startup_orphan_admissions: dict[str, TranscriptRecord] = {}
        self._background_job_cancel_requests: set[str] = set()
        # Scheduler-owned immutable routes are handed to the worker without
        # widening the long-standing private runner call signature.  This also
        # keeps test and extension mocks that implement the legacy signature
        # source-compatible.
        self._scheduled_frozen_routes: dict[str, FrozenTranscriptionRoute] = {}
        self._job_id_cache_limit = env_int(
            "SCRIBER_JOB_ID_CACHE_LIMIT",
            1000,
            minimum=25,
            maximum=10_000,
        )
        self._latency_metrics_store = latency_metrics_store or LatencyMetricsStore()
        self._provider_http_transport = provider_http_transport or ProviderHttpTransport()
        self._local_polisher = local_polisher or LocalPolishing()
        self._local_polishing_watch_tasks: dict[str, asyncio.Task] = {}
        self._local_polishing_prewarm_tasks: dict[str, asyncio.Task] = {}
        self._local_polishing_prewarm_target: str | None = None
        self._local_polishing_close_task: asyncio.Task | None = None
        self._metrics_persist_tasks: set[asyncio.Task] = set()
        self._transcript_persist_tasks: set[asyncio.Task] = set()
        self._detached_task_supervisor = AsyncTaskSupervisor(owner="web controller")
        self._live_mic_finalizer_supervisor = AsyncTaskSupervisor(owner="live mic finalization")
        self._job_max_attempts = env_int("SCRIBER_JOB_MAX_ATTEMPTS", 3, minimum=1, maximum=20)
        self._job_concurrency_limit = env_int(
            "SCRIBER_JOB_CONCURRENCY",
            25,
            minimum=1,
            maximum=100,
        )
        self._job_retry_base_seconds = env_float("SCRIBER_JOB_RETRY_BASE_SEC", 5.0, minimum=0.1, maximum=3600.0)
        self._job_retry_max_seconds = env_float(
            "SCRIBER_JOB_RETRY_MAX_SEC",
            120.0,
            minimum=self._job_retry_base_seconds,
            maximum=86_400.0,
        )
        provider_fallbacks = [p.strip() for p in os.getenv("SCRIBER_STT_FALLBACKS", "").split(",") if p.strip()]
        breaker = ProviderCircuitBreaker(
            failure_threshold=env_int("SCRIBER_BREAKER_FAILURE_THRESHOLD", 3, minimum=1, maximum=100),
            cooldown_seconds=env_float("SCRIBER_BREAKER_COOLDOWN_SEC", 30.0, minimum=1.0, maximum=86_400.0),
        )
        self._provider_breaker = breaker
        self._provider_router = ProviderRouter(
            default_provider_getter=lambda: str(getattr(Config, "DEFAULT_STT_SERVICE", "") or ""),
            fallbacks=provider_fallbacks,
            breaker=breaker,
        )
        self._retry_scheduler = RetryScheduler(
            loop=self._loop,
            trigger=lambda: self.resume_pending_jobs(
                limit=self._job_concurrency_limit,
                recover_running=False,
            ),
        )
        self._validate_ws_contracts = os.getenv("SCRIBER_VALIDATE_WS_CONTRACTS", "0").strip() in {
            "1",
            "true",
            "True",
        }
        self._keyboard = None

        self._is_listening = False
        self._is_stopping = False  # Track if stop is in progress
        self._live_transcribing_visible = False
        self._pending_post_processing_fallback_event: tuple[float, dict[str, Any]] | None = None
        self._live_mic_stop_owner: object | None = None
        self._live_mic_provider_failure_recorded: set[str] = set()
        self._pending_live_mic_native_cleanup: tuple[str, Any] | None = None
        self._listening_lock = asyncio.Lock()  # Prevent race conditions on rapid hotkey presses
        self._mic_prewarm = RustAudioPrewarmManager()
        self._mic_prewarm_task: asyncio.Task | None = None
        self._mic_post_recording_prewarm_handle: asyncio.TimerHandle | None = None
        self._mic_post_recording_prewarm_stop_task: asyncio.Task | None = None
        self._mic_watchdog_task: asyncio.Task | None = None
        self._last_mic_watchdog_warning_at = 0.0
        self._last_mic_watchdog_warning_snapshot: dict[str, Any] | None = None
        try:
            self._mic_watchdog_interval_seconds = max(
                0.0,
                float(os.getenv("SCRIBER_MIC_WATCHDOG_INTERVAL_SEC", "5.0") or 5.0),
            )
        except Exception:
            self._mic_watchdog_interval_seconds = 5.0
        try:
            self._mic_watchdog_callback_gap_seconds = max(
                2.0,
                float(os.getenv("SCRIBER_MIC_WATCHDOG_CALLBACK_GAP_SEC", "15.0") or 15.0),
            )
        except Exception:
            self._mic_watchdog_callback_gap_seconds = 15.0
        self._pending_hotkey_toggle = False
        self._background_stop_task: asyncio.Task | None = None
        self._pending_live_mic_start: LiveMicStartCommand | None = None
        self._live_mic_finalizer_tasks: set[asyncio.Future[Any]] = set()
        self._live_mic_finalizer_owners: dict[object, tuple[str, asyncio.Task]] = {}
        self._live_mic_finalizing_records: dict[str, TranscriptRecord] = {}
        self._live_mic_finalization_done: dict[str, asyncio.Future[None]] = {}
        self._live_mic_insertion_done: dict[str, asyncio.Future[None]] = {}
        self._live_mic_injection_predecessors: dict[str, asyncio.Future[None]] = {}
        self._live_mic_start_generation = 0
        self._push_to_talk_revision = 0
        self._push_to_talk_owner: PushToTalkCommand | None = None
        self._live_mic_start_in_progress_generation: int | None = None
        self._live_mic_cancel_start_generation: int | None = None
        self._live_mic_start_task: asyncio.Task | None = None
        self._last_hotkey_deferred_log = 0.0
        self._last_ptt_error_log = 0.0
        self._last_toggle_poll_error_log = 0.0
        self._last_hotkey_dispatch_at = 0.0
        try:
            self._hotkey_dispatch_debounce_seconds = max(
                0.05,
                float(os.getenv("SCRIBER_HOTKEY_DISPATCH_DEBOUNCE_SEC", "0.25") or 0.25),
            )
        except Exception:
            self._hotkey_dispatch_debounce_seconds = 0.25
        self._live_toggle_start_grace_seconds = env_float(
            _LIVE_MIC_TOGGLE_START_GRACE_ENV,
            0.35,
            minimum=0.0,
            maximum=2.0,
        )
        self._ignore_toggle_stop_until = 0.0
        self._last_duplicate_start_toggle_log = 0.0
        self._status = "Stopped"
        self._started_at_iso = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        self._started_at_monotonic = time.monotonic()
        self._session_id: str | None = None
        self._post_processing_session_ids: set[str] = set()
        self._post_processing_diagnostics: deque[dict[str, Any]] = deque(maxlen=30)
        self._post_processing_diagnostics_lock = threading.Lock()
        self._recording_state_machine = RecordingStateMachine()
        self._hot_path_tracers: dict[str, HotPathTracer] = {}
        self._hot_path_reports_emitted: set[str] = set()
        self._hot_path_lock = threading.Lock()
        self._frontend_ready: dict[str, Any] | None = None
        self._frontend_ready_lock = threading.Lock()
        self._frontend_performance: dict[str, Any] | None = None
        self._frontend_performance_events: deque[dict[str, Any]] = deque(maxlen=256)
        self._frontend_performance_lock = threading.Lock()

        self._current: TranscriptRecord | None = None
        self._current_lock = threading.Lock()
        self._history: list[TranscriptRecord] = []
        self._history_by_id: dict[str, TranscriptRecord] = {}
        self._history_cache_limit = max(
            25,
            env_int("SCRIBER_HISTORY_CACHE_LIMIT", 250, minimum=25, maximum=1000),
        )
        self._transcript_persistence_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._deleted_transcript_ids: dict[str, None] = {}
        self._last_audio_broadcast = 0.0
        self._overlay_audio_enabled = False
        self._mic_low_level_since: float | None = None
        self._mic_input_warning = ""
        self._mic_input_warning_code = ""
        self._mic_input_warning_actions: list[dict[str, str]] = []
        try:
            self._mic_low_rms_threshold = max(
                0.0,
                float(os.getenv("SCRIBER_MIC_LOW_RMS_THRESHOLD", "0.001") or 0.001),
            )
        except Exception:
            self._mic_low_rms_threshold = 0.001
        try:
            self._mic_low_rms_clear_threshold = max(
                self._mic_low_rms_threshold,
                float(os.getenv("SCRIBER_MIC_LOW_RMS_CLEAR_THRESHOLD", "0.0025") or 0.0025),
            )
        except Exception:
            self._mic_low_rms_clear_threshold = 0.0025
        try:
            self._mic_low_rms_warn_after_secs = max(
                1.0,
                float(os.getenv("SCRIBER_MIC_LOW_RMS_WARN_AFTER_SECS", "6.0") or 6.0),
            )
        except Exception:
            self._mic_low_rms_warn_after_secs = 6.0
        self._history_broadcast_last = 0.0
        self._history_broadcast_handle: asyncio.TimerHandle | None = None
        self._history_broadcast_pending_payload: dict[str, str] | None = None
        self._history_broadcast_interval = 0.25
        self._settings_persist_handle: asyncio.TimerHandle | None = None
        self._settings_persist_task: asyncio.Task | None = None
        self._settings_persist_pending = False
        self._settings_persist_json_only = False
        self._settings_persist_active_json_only = False
        self._settings_persist_generation = 0
        self._settings_persist_lock = asyncio.Lock()
        self._settings_update_lock = asyncio.Lock()
        try:
            self._settings_persist_debounce_seconds = max(
                0.0,
                float(os.getenv(_SETTINGS_PERSIST_DEBOUNCE_ENV, "0.5") or 0.5),
            )
        except Exception:
            self._settings_persist_debounce_seconds = 0.5
        try:
            self._settings_persist_retry_seconds = max(
                0.05,
                min(60.0, float(os.getenv("SCRIBER_SETTINGS_PERSIST_RETRY_SEC", "5") or 5)),
            )
        except Exception:
            self._settings_persist_retry_seconds = 5.0
        if Config.env_settings_migration_pending():
            self._schedule_settings_persist()
        elif Config.json_settings_migration_pending():
            self._schedule_settings_persist(json_only=True)

        self._downloads_dir = downloads_dir()

        # Overlay is initialized in background after server starts (see _prewarm_cache)
        # This avoids blocking app startup while ensuring overlay is ready for first hotkey
        self._overlay = None
        self._overlay_lock = asyncio.Lock()
        self._overlay_tasks: set[asyncio.Task] = set()

        # Initialize database schema only (transcript loading happens in background)
        db.init_database()
        self._transcript_artifacts = TranscriptArtifactStore(Path(db._DB_PATH))
        # Native capture ownership must survive controller/process races.  The
        # SQLite lease is authoritative across backend instances; the in-memory
        # claim and heartbeat are only this controller's handle to that lease.
        self._audio_admission_store = AudioAdmissionStore(Path(db._DB_PATH))
        self._audio_admission_store.initialize()
        self._audio_controller_id = f"controller-{os.getpid()}-{uuid4().hex}"
        self._persistent_audio_claim: AudioAdmissionClaim | None = None
        self._meeting_store = MeetingStore()
        self._meeting_store.initialize(speaker_library_enabled=bool(Config.VOICEPRINT_LIBRARY_OPT_IN))
        durable_voice_library_enabled = self._meeting_store.speaker_library_enabled()
        if durable_voice_library_enabled != bool(Config.VOICEPRINT_LIBRARY_OPT_IN):
            # The SQLite privacy gate is authoritative if a process stopped
            # after deleting/turning off voice data but before the debounced
            # settings file reached disk.
            Config.set_voiceprint_library_opt_in(durable_voice_library_enabled)
            self._schedule_settings_persist()
        self._meeting_import_store = MeetingImportStore(Path(db._DB_PATH))
        self._outlook_calendar = OutlookCalendarService(call_shell_ipc, Config.OUTLOOK_CLIENT_ID)
        self._speaker_model = WeSpeakerModel()
        self._speaker_diarizer = SherpaOnnxDiarizer()
        meetings_dir = data_dir() / "meetings"
        stale_voice_temp = (
            _lazy_export("MeetingFinalizer").cleanup_stale_voice_reprocess_temp(meetings_dir)
            if meetings_dir.is_dir()
            else 0
        )
        if stale_voice_temp:
            logger.info(
                "Removed {} stale local Meeting voice-processing temp directorie(s)",
                stale_voice_temp,
            )
        quarantined_meeting_chunks = MeetingAudioRecorder.quarantine_orphaned_partials(data_dir() / "meetings")
        if quarantined_meeting_chunks:
            logger.warning("Quarantined {} incomplete meeting audio chunk(s)", quarantined_meeting_chunks)
        interrupted_meetings = self._meeting_store.recover_interrupted()
        if interrupted_meetings:
            logger.warning("Recovered {} interrupted meeting workflow(s)", interrupted_meetings)
        self._meeting_recorders: dict[str, MeetingAudioRecorder] = {}
        self._meeting_device_test_active = False
        self._voice_enrollment_active = False
        self._meeting_tasks: dict[str, asyncio.Task] = {}
        self._meeting_import_tasks: dict[str, asyncio.Task] = {}
        self._meeting_import_upload_tasks: dict[str, asyncio.Task] = {}
        self._meeting_live_transcribers: dict[str, Any] = {}
        self._meeting_capture_watchdogs: dict[str, asyncio.Task] = {}
        self._meeting_last_level_broadcast: dict[tuple[str, str], float] = {}
        self._meeting_detection_task: asyncio.Task | None = None
        self._meeting_detection_wake = asyncio.Event()
        self._meeting_retention_task: asyncio.Task | None = None
        self._meeting_detection: dict[str, Any] | None = None
        self._dismissed_meeting_detections: set[str] = set()
        self._transcripts_loaded = False

        for import_job in self._meeting_import_store.list_cancel_requested():
            self._meeting_import_store.mark_canceled(import_job.id)
            shutil.rmtree(data_dir() / "meeting-imports" / import_job.id, ignore_errors=True)
        for import_job in self._meeting_import_store.list_incomplete_uploads():
            self._meeting_import_store.mark_failed(
                import_job.id,
                error_code="upload_interrupted",
                error_message="Scriber stopped before the upload was committed.",
            )
            shutil.rmtree(data_dir() / "meeting-imports" / import_job.id, ignore_errors=True)
        cleanup_terminal_upload_staging(self._meeting_import_store, data_dir())
        if self._loop.is_running():
            for import_job in self._meeting_import_store.list_recoverable():
                self.schedule_meeting_import(import_job.id)

        self._device_monitor = DeviceMonitor(
            sample_rate=int(getattr(Config, "SAMPLE_RATE", 16000) or 16000),
            channels=max(1, int(getattr(Config, "CHANNELS", 1) or 1)),
        )
        disable_device_monitor = os.getenv("SCRIBER_DISABLE_DEVICE_MONITOR", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        self._device_monitor_enabled = not disable_device_monitor
        if not disable_device_monitor:
            self._device_monitor.on_devices_changed(self._mic_prewarm.update_input_devices)
            self._device_monitor.on_devices_changed(self._on_devices_changed)
            self._device_monitor.on_portaudio_refresh_quiesce(
                self._mic_prewarm.quiesce_for_device_refresh,
                self._mic_prewarm.resume_after_device_refresh,
            )
            self._device_monitor.start()
        else:
            self._device_monitor_startup_ready.set()
            self._schedule_idle_mic_prewarm()
        self._start_mic_watchdog()
        if os.name == "nt" and shell_ipc_available():
            self._meeting_detection_task = self._loop.create_task(
                self._meeting_detection_loop(), name="meeting-detection"
            )
        if self._loop.is_running():
            maintenance = self._meeting_maintenance_loop()
            scheduled = self._loop.create_task(maintenance, name="meeting-maintenance")
            if isinstance(scheduled, asyncio.Future):
                self._meeting_retention_task = scheduled
            else:
                # Some controller unit tests use a non-scheduling loop double.
                maintenance.close()


APP_CONTROLLER: web.AppKey[ScriberWebController] = web.AppKey("controller", ScriberWebController)
APP_PROVIDER_REPLAY: web.AppKey[ProviderReplayRegistry] = web.AppKey(
    "provider_replay",
    ProviderReplayRegistry,
)

if __name__ == "__main__":
    from src.web_api import main as _canonical_main

    _canonical_main()
