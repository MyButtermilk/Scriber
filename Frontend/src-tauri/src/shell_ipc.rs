use serde_json::{json, Value};
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, MutexGuard, OnceLock,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
use uuid::Uuid;

use crate::audio_devices::{
    collect_native_capture_endpoint_inventory, native_device_event_status_payload,
    run_passive_audio_probe, PassiveAudioProbeOptions,
};
use crate::audio_frame_pipe::{AUDIO_FRAME_HEADER_LEN, AUDIO_FRAME_VERSION};
use crate::audio_sidecar_client::{
    audio_sidecar_executable_available, call_audio_sidecar_command, AudioSidecarCallResult,
};

const API_VERSION: &str = "1";
const MAX_REQUEST_BYTES: usize = 512 * 1024;
const PIPE_BUFFER_BYTES: u32 = 64 * 1024;
const SHELL_IPC_PIPE_SECURITY_FALLBACK_SDDL: &str = "D:P(A;;GA;;;SY)(A;;GA;;;BA)(A;;GA;;;OW)";
const SE_GROUP_LOGON_ID_MASK: u32 = 0xC000_0000;
const MAX_INJECT_TEXT_BYTES: usize = 384 * 1024;
const DEFAULT_CLIPBOARD_RETRIES: u32 = 5;
const DEFAULT_CLIPBOARD_RETRY_DELAY_MS: u64 = 5;
const DEFAULT_RESTORE_DELAY_MS: u64 = 1500;
const DEFAULT_INJECT_DEADLINE_MS: u64 = 2_000;
const CLIENT_READ_TIMEOUT_MS: u64 = 750;
const CLIENT_RESPONSE_ACK_TIMEOUT_MS: u64 = 1_000;
const MAX_RESPONSE_ACK_BYTES: usize = 1_024;
const SHELL_IPC_CLIENT_WORKER_LIMIT: usize = 6;
const SHELL_IPC_PIPE_INSTANCE_LIMIT: u32 = (SHELL_IPC_CLIENT_WORKER_LIMIT as u32) + 1;
const SHELL_IPC_SHUTDOWN_GRACE_MS: u64 = 1_000;
const SHELL_IPC_SERVER_JOIN_GRACE_MS: u64 = 1_250;

#[derive(Debug, Clone)]
struct InjectTextOptions {
    text: String,
    expected_foreground_title: String,
    restore_clipboard: bool,
    restore_delay_ms: u64,
    pre_delay_ms: u64,
    pre_delay_mode: String,
    dispatch: String,
    max_clipboard_retries: u32,
    clipboard_retry_delay_ms: u64,
    deadline_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct AudioCaptureStartOptions {
    sample_rate: u32,
    channels: u16,
    block_size: u32,
    device_preference: String,
    port_audio_label: String,
    native_endpoint_id_hash: String,
    prebuffer_ms: u32,
    prewarm_id: String,
    provider_replay_fixture_exact_end: bool,
    audio_preparation: Value,
}

#[derive(Debug)]
struct ShellCommandError {
    code: &'static str,
    reason: String,
    payload: Value,
}

impl ShellCommandError {
    fn new(code: &'static str, reason: impl Into<String>) -> Self {
        Self {
            code,
            reason: reason.into(),
            payload: json!({}),
        }
    }

    fn with_payload(mut self, payload: Value) -> Self {
        self.payload = payload;
        self
    }
}

fn inject_text_mutation_lock() -> MutexGuard<'static, ()> {
    static LANE: OnceLock<Mutex<()>> = OnceLock::new();
    LANE.get_or_init(|| Mutex::new(()))
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner())
}

static OVERLAY_AUDIO_LEVEL_IN_FLIGHT: AtomicBool = AtomicBool::new(false);

struct OverlayAudioLevelSlotGuard;

impl OverlayAudioLevelSlotGuard {
    fn try_acquire() -> Option<Self> {
        OVERLAY_AUDIO_LEVEL_IN_FLIGHT
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .ok()
            .map(|_| Self)
    }
}

impl Drop for OverlayAudioLevelSlotGuard {
    fn drop(&mut self) {
        OVERLAY_AUDIO_LEVEL_IN_FLIGHT.store(false, Ordering::Release);
    }
}

#[derive(Debug, Clone)]
pub struct ShellIpcConfig {
    pub pipe_name: String,
    pub token: String,
}

impl ShellIpcConfig {
    pub fn new() -> Self {
        let id = Uuid::new_v4().simple().to_string();
        Self {
            pipe_name: format!(r"\\.\pipe\scriber-shell-{id}"),
            token: Uuid::new_v4().simple().to_string(),
        }
    }

    pub fn pipe_name_hash(&self) -> String {
        hash_sensitive_identifier(&self.pipe_name)
    }
}

pub struct ShellIpcServerHandle {
    pipe_name: String,
    stop: Arc<AtomicBool>,
    #[cfg(windows)]
    shutdown_event: Arc<Win32Event>,
    #[cfg(windows)]
    worker_gate: Arc<WorkerSlotGate>,
    join_handle: Option<JoinHandle<()>>,
}

impl Drop for ShellIpcServerHandle {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        #[cfg(windows)]
        {
            self.shutdown_event.set();
            self.worker_gate.notify_all();
        }
        if let Some(join_handle) = self.join_handle.take() {
            let deadline = Instant::now() + Duration::from_millis(SHELL_IPC_SERVER_JOIN_GRACE_MS);
            while !join_handle.is_finished() && Instant::now() < deadline {
                // Retrying the wake closes the small race where the accept loop is between pipe
                // instances when shutdown starts. Never turn Drop into an unbounded join.
                wake_pipe_server(&self.pipe_name);
                thread::sleep(Duration::from_millis(5));
            }
            if join_handle.is_finished() {
                let _ = join_handle.join();
            }
        } else {
            wake_pipe_server(&self.pipe_name);
        }
    }
}

pub fn start_shell_ipc_server<L>(
    config: ShellIpcConfig,
    log: L,
) -> Result<Option<ShellIpcServerHandle>, String>
where
    L: FnMut(String) + Send + 'static,
{
    start_shell_ipc_server_impl(config, log)
}

#[cfg(windows)]
fn start_shell_ipc_server_impl<L>(
    config: ShellIpcConfig,
    mut log: L,
) -> Result<Option<ShellIpcServerHandle>, String>
where
    L: FnMut(String) + Send + 'static,
{
    let stop = Arc::new(AtomicBool::new(false));
    let shutdown_event = Arc::new(Win32Event::new_manual_reset()?);
    let worker_gate = Arc::new(WorkerSlotGate::new(SHELL_IPC_CLIENT_WORKER_LIMIT));
    let stop_for_thread = Arc::clone(&stop);
    let shutdown_event_for_thread = Arc::clone(&shutdown_event);
    let worker_gate_for_thread = Arc::clone(&worker_gate);
    let pipe_name = config.pipe_name.clone();
    let pipe_name_for_thread = pipe_name.clone();
    let join_handle = thread::Builder::new()
        .name("shell-ipc".to_string())
        .spawn(move || {
            run_shell_ipc_server(
                config,
                stop_for_thread,
                shutdown_event_for_thread,
                worker_gate_for_thread,
                &mut log,
            )
        })
        .map_err(|err| format!("could not spawn shell IPC thread: {err}"))?;

    Ok(Some(ShellIpcServerHandle {
        pipe_name: pipe_name_for_thread,
        stop,
        shutdown_event,
        worker_gate,
        join_handle: Some(join_handle),
    }))
}

#[cfg(not(windows))]
fn start_shell_ipc_server_impl<L>(
    _config: ShellIpcConfig,
    mut log: L,
) -> Result<Option<ShellIpcServerHandle>, String>
where
    L: FnMut(String) + Send + 'static,
{
    log("shell IPC unavailable on this platform".to_string());
    Ok(None)
}

fn handle_shell_ipc_request(raw: &str, expected_token: &str) -> String {
    contain_shell_ipc_request_panic(raw, || {
        handle_shell_ipc_request_unchecked(raw, expected_token)
    })
}

fn contain_shell_ipc_request_panic<F>(raw: &str, dispatch: F) -> String
where
    F: FnOnce() -> String,
{
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(dispatch)) {
        Ok(response) => response,
        Err(_) => {
            let request = serde_json::from_str::<Value>(raw).ok();
            let request_id = request
                .as_ref()
                .and_then(|request| request.get("requestId"))
                .and_then(Value::as_str)
                .map(|value| value.chars().take(128).collect::<String>())
                .unwrap_or_default();
            let command = request
                .as_ref()
                .and_then(|request| request.get("command"))
                .and_then(Value::as_str)
                .map(|value| value.chars().take(64).collect::<String>())
                .unwrap_or_else(|| "unknown".to_string());
            response_line(
                &request_id,
                false,
                "internalCommandPanic",
                &format!("shell command failed internally ({command})"),
                Instant::now(),
                json!({}),
            )
        }
    }
}

fn handle_shell_ipc_request_unchecked(raw: &str, expected_token: &str) -> String {
    let started = Instant::now();
    let parsed = serde_json::from_str::<Value>(raw);
    let request = match parsed {
        Ok(Value::Object(map)) => map,
        Ok(_) => {
            return response_line(
                "",
                false,
                "invalidRequest",
                "request must be an object",
                started,
                json!({}),
            )
        }
        Err(_) => {
            return response_line(
                "",
                false,
                "invalidJson",
                "request must be valid JSON",
                started,
                json!({}),
            )
        }
    };

    let request_id = request
        .get("requestId")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let api_version = request
        .get("apiVersion")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if api_version != API_VERSION {
        return response_line(
            request_id,
            false,
            "apiVersionMismatch",
            "unsupported apiVersion",
            started,
            json!({}),
        );
    }

    let provided_token = request
        .get("token")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if provided_token != expected_token {
        return response_line(
            request_id,
            false,
            "unauthorized",
            "invalid shell IPC token",
            started,
            json!({}),
        );
    }

    let command = request
        .get("command")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let payload = request.get("payload").unwrap_or(&Value::Null);
    match command {
        "ping" => response_line(
            request_id,
            true,
            "",
            "",
            started,
            json!({
                "pong": true,
                "server": "tauri",
            }),
        ),
        "capabilities" => response_line(
            request_id,
            true,
            "",
            "",
            started,
            json!({
                "commands": [
                    "ping",
                    "capabilities",
                    "benchmarkProviderReplayArm",
                    "injectText",
                    "setDiagnosticLoggingEnabled",
                    "nativeDeviceEventsStatus",
                    "audioEndpointInventory",
                    "audioProbe",
                    "audioCaptureStart",
                    "audioCaptureStop",
                    "audioCaptureArtifactRelease",
                    "audioPrewarmStart",
                    "audioPrewarmStatus",
                    "audioPrewarmStop",
                    "audioMeetingStart",
                    "audioMeetingStatus",
                    "audioMeetingPause",
                    "audioMeetingResume",
                    "audioMeetingStop",
                    "meetingDetectionStatus",
                    "outlookCredentialStore",
                    "outlookCredentialStatus",
                    "outlookCredentialDelete",
                    "outlookAuthorizationCodeExchange",
                    "outlookTokenAcquire",
                    "overlayPrepare",
                    "overlayShow",
                    "overlayHide",
                    "overlayAudioLevel",
                    "overlayStatus",
                    "postProcessingFallbackNotify",
                    "liveMicErrorNotify",
                    "dictationInsertionSkippedNotify",
                ],
                "textInjection": true,
                "nativeDeviceEventsStatus": true,
                "audioEndpointInventory": true,
                "audioProbe": true,
                "audioCapturePrototype": false,
                "audioPrewarmPrototype": false,
                "audioMeetingCapture": true,
                "meetingDetection": cfg!(windows),
                "audioSidecar": {
                    "executableAvailable": audio_sidecar_executable_available(),
                    "stdioProtocolVersion": "1",
                },
                "nativeOverlay": {
                    "renderer": "tauri-webview",
                    "windowLabel": crate::native_overlay::OVERLAY_WINDOW_LABEL,
                },
                "audioFrameProtocol": audio_frame_protocol_payload(),
            }),
        ),
        "benchmarkProviderReplayArm" => {
            match crate::arm_benchmark_provider_replay_activation(payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(reason) => response_line(
                    request_id,
                    false,
                    "benchmarkActivationArmRejected",
                    &reason,
                    started,
                    json!({}),
                ),
            }
        }
        "setDiagnosticLoggingEnabled" => match payload.get("enabled").and_then(Value::as_bool) {
            Some(enabled) => {
                crate::diagnostic_logging::set_enabled(enabled);
                response_line(
                    request_id,
                    true,
                    "",
                    "",
                    started,
                    json!({"enabled": enabled}),
                )
            }
            None => response_line(
                request_id,
                false,
                "invalidDiagnosticLoggingSetting",
                "enabled must be a boolean",
                started,
                json!({}),
            ),
        },
        "injectText" => {
            let _mutation_guard = inject_text_mutation_lock();
            match inject_text(payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(err) => response_line(
                    request_id,
                    false,
                    err.code,
                    &err.reason,
                    started,
                    err.payload,
                ),
            }
        }
        "nativeDeviceEventsStatus" => response_line(
            request_id,
            true,
            "",
            "",
            started,
            native_device_event_status_payload(),
        ),
        "meetingDetectionStatus" => match detect_meeting_context() {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(err) => response_line(
                request_id,
                false,
                "meetingDetectionUnavailable",
                &err,
                started,
                json!({}),
            ),
        },
        "audioEndpointInventory" => match collect_native_capture_endpoint_inventory()
            .map_err(|err| ShellCommandError::new("audioEndpointInventoryFailed", err))
        {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioProbe" => match parse_audio_probe_options(payload).and_then(|options| {
            run_passive_audio_probe(options)
                .map_err(|err| ShellCommandError::new("audioProbeFailed", err))
        }) {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "overlayAudioLevel" => {
            let Some(_audio_level_slot) = OverlayAudioLevelSlotGuard::try_acquire() else {
                return response_line(
                    request_id,
                    true,
                    "",
                    "",
                    started,
                    json!({
                        "dropped": true,
                        "coalesced": true,
                    }),
                );
            };
            match crate::native_overlay::handle_shell_command_on_ui_thread(command, payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(err) => response_line(
                    request_id,
                    false,
                    "overlayUnavailable",
                    &err,
                    started,
                    json!({
                        "renderer": "tauri-webview",
                        "windowLabel": crate::native_overlay::OVERLAY_WINDOW_LABEL,
                    }),
                ),
            }
        }
        "overlayPrepare" | "overlayShow" | "overlayHide" | "overlayStatus" => {
            match crate::native_overlay::handle_shell_command_on_ui_thread(command, payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(err) => response_line(
                    request_id,
                    false,
                    "overlayUnavailable",
                    &err,
                    started,
                    json!({
                        "renderer": "tauri-webview",
                        "windowLabel": crate::native_overlay::OVERLAY_WINDOW_LABEL,
                    }),
                ),
            }
        }
        "postProcessingFallbackNotify" => {
            match crate::native_overlay::show_post_processing_fallback_notification(payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(err) => response_line(
                    request_id,
                    false,
                    "desktopNotificationUnavailable",
                    &err,
                    started,
                    json!({ "accepted": false }),
                ),
            }
        }
        "liveMicErrorNotify" => {
            match crate::native_overlay::show_live_mic_error_notification(payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(err) => response_line(
                    request_id,
                    false,
                    "desktopNotificationUnavailable",
                    &err,
                    started,
                    json!({ "accepted": false }),
                ),
            }
        }
        "dictationInsertionSkippedNotify" => {
            match crate::native_overlay::show_dictation_insertion_skipped_notification(payload) {
                Ok(payload) => response_line(request_id, true, "", "", started, payload),
                Err(_) => response_line(
                    request_id,
                    false,
                    "desktopNotificationUnavailable",
                    "",
                    started,
                    json!({ "accepted": false }),
                ),
            }
        }
        "audioCaptureStart" => match parse_audio_capture_start_options(payload) {
            Ok(options) => {
                let result = call_audio_sidecar_command(
                    "captureStart",
                    audio_capture_start_sidecar_payload(&options),
                );
                let payload =
                    audio_capture_shell_payload(&options, result.payload.clone(), &result);
                response_line(
                    request_id,
                    result.success,
                    result.error_code.as_deref().unwrap_or(""),
                    result.fallback_reason.as_deref().unwrap_or(""),
                    started,
                    payload,
                )
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioCaptureStop" => match parse_audio_capture_stop_payload(payload) {
            Ok((stream_id, demote_to_prewarm)) => {
                let result = call_audio_sidecar_command(
                    "captureStop",
                    json!({
                        "streamId": stream_id,
                        "artifactHandoff": true,
                        "demoteToPrewarm": demote_to_prewarm,
                    }),
                );
                let payload = audio_capture_stop_shell_payload(result.payload.clone(), &result);
                audio_sidecar_result_response_line(request_id, started, payload, &result)
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioCaptureArtifactRelease" => {
            match parse_audio_capture_artifact_release_payload(payload) {
                Ok(lease_id) => {
                    let result = call_audio_sidecar_command(
                        "captureArtifactRelease",
                        json!({"leaseId": lease_id}),
                    );
                    audio_sidecar_result_response_line(
                        request_id,
                        started,
                        result.payload.clone(),
                        &result,
                    )
                }
                Err(err) => response_line(
                    request_id,
                    false,
                    err.code,
                    &err.reason,
                    started,
                    err.payload,
                ),
            }
        }
        "audioPrewarmStart" => match parse_audio_capture_start_options(payload) {
            Ok(options) => {
                let result = call_audio_sidecar_command(
                    "prewarmStart",
                    audio_prewarm_start_sidecar_payload(&options),
                );
                let payload =
                    audio_prewarm_shell_payload(&options, result.payload.clone(), &result);
                response_line(
                    request_id,
                    result.success,
                    result.error_code.as_deref().unwrap_or(""),
                    result.fallback_reason.as_deref().unwrap_or(""),
                    started,
                    payload,
                )
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioPrewarmStop" => match parse_audio_prewarm_stop_payload(payload) {
            Ok(prewarm_id) => {
                let result = call_audio_sidecar_command(
                    "prewarmStop",
                    json!({
                        "prewarmId": prewarm_id,
                    }),
                );
                let payload = audio_prewarm_stop_shell_payload(result.payload.clone(), &result);
                audio_sidecar_result_response_line(request_id, started, payload, &result)
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioPrewarmStatus" => match parse_audio_prewarm_stop_payload(payload) {
            Ok(prewarm_id) => {
                let result = call_audio_sidecar_command(
                    "prewarmStatus",
                    json!({
                        "prewarmId": prewarm_id,
                    }),
                );
                let payload = audio_prewarm_status_shell_payload(result.payload.clone(), &result);
                response_line(
                    request_id,
                    result.success,
                    result.error_code.as_deref().unwrap_or(""),
                    result.fallback_reason.as_deref().unwrap_or(""),
                    started,
                    payload,
                )
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioMeetingStart" | "audioMeetingResume" => match start_meeting_audio(payload) {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioMeetingStatus" => match status_meeting_audio(payload) {
            Ok((payload, result)) => {
                audio_sidecar_result_response_line(request_id, started, payload, &result)
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "audioMeetingPause" | "audioMeetingStop" => match stop_meeting_audio(payload) {
            Ok((payload, result)) => {
                audio_sidecar_result_response_line(request_id, started, payload, &result)
            }
            Err(err) => response_line(
                request_id,
                false,
                err.code,
                &err.reason,
                started,
                err.payload,
            ),
        },
        "outlookCredentialStore" => match outlook_credential_store(payload) {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(reason) => response_line(
                request_id,
                false,
                "outlookCredentialStoreFailed",
                &reason,
                started,
                json!({}),
            ),
        },
        "outlookCredentialStatus" => match outlook_credential_status() {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(reason) => response_line(
                request_id,
                false,
                "outlookCredentialStatusFailed",
                &reason,
                started,
                json!({}),
            ),
        },
        "outlookCredentialDelete" => match outlook_credential_delete() {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(reason) => response_line(
                request_id,
                false,
                "outlookCredentialDeleteFailed",
                &reason,
                started,
                json!({}),
            ),
        },
        "outlookAuthorizationCodeExchange" => match outlook_token_request(payload, true) {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(reason) => response_line(
                request_id,
                false,
                "outlookAuthorizationFailed",
                &reason,
                started,
                json!({}),
            ),
        },
        "outlookTokenAcquire" => match outlook_token_request(payload, false) {
            Ok(payload) => response_line(request_id, true, "", "", started, payload),
            Err(reason) => response_line(
                request_id,
                false,
                "outlookTokenAcquireFailed",
                &reason,
                started,
                json!({}),
            ),
        },
        _ => response_line(
            request_id,
            false,
            "unknownCommand",
            "unsupported shell IPC command",
            started,
            json!({}),
        ),
    }
}

const OUTLOOK_CREDENTIAL_TARGET: &str = "Scriber.Outlook.RefreshToken.v1";

include!("shell_ipc_audio_outlook.rs");
include!("shell_ipc_inject.rs");
include!("shell_ipc_win32.rs");

#[cfg(test)]
mod tests {
    include!("tests/shell_ipc_test.rs");
}
