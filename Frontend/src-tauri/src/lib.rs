mod audio_codec;
mod audio_devices;
mod audio_frame_pipe;
mod audio_sidecar_client;
mod desktop_update;
mod diagnostic_logging;
mod export_dialog;
mod native_overlay;
mod outlook_config;
mod redaction;
#[cfg(windows)]
mod remote_hotkey;
mod shell_ipc;
mod win32_overlay;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
#[cfg(windows)]
use std::sync::OnceLock;
use std::{
    env,
    fs::{self, OpenOptions},
    io::{Read, Write},
    net::{SocketAddr, TcpListener, TcpStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, MutexGuard,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tauri::{
    image::Image,
    menu::{Menu, MenuItem, PredefinedMenuItem, Submenu},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    window::Color,
    AppHandle, Emitter, LogicalPosition, Manager, Runtime, WebviewUrl, WebviewWindow,
    WebviewWindowBuilder,
};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, Shortcut, ShortcutState};
use url::{form_urlencoded, Url};
use uuid::Uuid;
#[cfg(windows)]
use windows::Win32::Graphics::Dwm::{
    DwmSetWindowAttribute, DWMWA_BORDER_COLOR, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND,
};
#[cfg(windows)]
use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, GlobalFree, ERROR_ALREADY_EXISTS, ERROR_FILE_NOT_FOUND,
    ERROR_SUCCESS, HANDLE, WAIT_OBJECT_0,
};
#[cfg(windows)]
use windows_sys::Win32::System::DataExchange::{
    CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData,
};
#[cfg(windows)]
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
#[cfg(windows)]
use windows_sys::Win32::System::Memory::{GlobalAlloc, GlobalLock, GlobalUnlock, GMEM_MOVEABLE};
#[cfg(windows)]
use windows_sys::Win32::System::Ole::CF_UNICODETEXT;
#[cfg(windows)]
use windows_sys::Win32::System::Performance::{QueryPerformanceCounter, QueryPerformanceFrequency};
#[cfg(windows)]
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegCreateKeyExW, RegDeleteValueW, RegOpenKeyExW, RegQueryValueExW, RegSetValueExW,
    HKEY, HKEY_CURRENT_USER, KEY_QUERY_VALUE, KEY_READ, KEY_SET_VALUE, REG_OPTION_NON_VOLATILE,
    REG_SZ,
};
#[cfg(windows)]
use windows_sys::Win32::System::Threading::{
    CreateEventW, CreateMutexW, ReleaseMutex, SetEvent, WaitForSingleObject, INFINITE,
};
#[cfg(windows)]
use windows_sys::Win32::UI::WindowsAndMessaging::{
    CreateIconFromResourceEx, DestroyIcon, SendMessageW, HICON, ICON_BIG, ICON_SMALL,
    LR_DEFAULTCOLOR, WM_GETICON, WM_SETICON,
};
const DEFAULT_HOST: &str = "127.0.0.1";
const DEFAULT_PORT: u16 = 8765;
const BACKEND_START_TIMEOUT: Duration = Duration::from_secs(30);
const BACKEND_START_TIMEOUT_ENV: &str = "SCRIBER_BACKEND_START_TIMEOUT_MS";
const BACKEND_UNHEALTHY_TIMEOUT: Duration = Duration::from_secs(30);
const BACKEND_UNHEALTHY_TIMEOUT_ENV: &str = "SCRIBER_BACKEND_UNHEALTHY_TIMEOUT_MS";
const BACKEND_SUPERVISOR_IDLE_INTERVAL: Duration = Duration::from_secs(15);
const BACKEND_GRACEFUL_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(6);
const BACKEND_TERMINATE_TIMEOUT: Duration = Duration::from_secs(2);
const BACKEND_TERMINATE_POLL_INTERVAL: Duration = Duration::from_millis(25);
const BACKEND_HEALTH_MAX_RESPONSE_BYTES: u64 = 64 * 1024;
#[cfg(windows)]
// Microsoft documents 0xFFFFFFFE as COLOR_NONE for DWMWA_BORDER_COLOR. Keep
// the native DWM border disabled so the WebView's CSS theme reveal owns every
// visible edge of the frameless main window.
const DWM_COLOR_NONE: u32 = 0xFFFF_FFFE;
static INITIAL_MAIN_WINDOW_REVEALED: AtomicBool = AtomicBool::new(false);
static BENCHMARK_PROVIDER_REPLAY_ARM: Mutex<Option<BenchmarkProviderReplayArm>> = Mutex::new(None);
const BACKEND_JSON_MAX_RESPONSE_BYTES: u64 = 32 * 1024 * 1024;
const DEFAULT_LIVE_MIC_HOTKEY: &str = "ctrl+shift+d";
const DEFAULT_POST_PROCESSING_HOTKEY: &str = "ctrl+shift+f";
const DEFAULT_MEETING_HOTKEY: &str = "ctrl+shift+m";
const MEETING_HOTKEY_FALLBACK: &str = "ctrl+alt+shift+m";
const MEETING_HOTKEY_BACKEND_PATH: &str = "/api/meetings/hotkey";
const MEETING_WORKSPACE_PATH: &str = "/meetings";
const FORCE_MANAGED_BACKEND_ENV: &str = "SCRIBER_FORCE_MANAGED_BACKEND";
const SESSION_TOKEN_ENV: &str = "SCRIBER_SESSION_TOKEN";
const SHELL_IPC_PIPE_ENV: &str = "SCRIBER_SHELL_IPC_PIPE";
const SHELL_IPC_TOKEN_ENV: &str = "SCRIBER_SHELL_IPC_TOKEN";
const SHELL_IPC_API_VERSION_ENV: &str = "SCRIBER_SHELL_IPC_API_VERSION";
const DISABLE_HOTKEYS_ENV: &str = "SCRIBER_DISABLE_HOTKEYS";
const TAURI_GLOBAL_HOTKEY_ENV: &str = "SCRIBER_TAURI_GLOBAL_HOTKEY";
const TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV: &str = "SCRIBER_TAURI_BENCHMARK_HOTKEY_RUN_ID";
const B7_PROVIDER_REPLAY_RUN_ID_ENV: &str = "SCRIBER_B7_PROVIDER_REPLAY_RUN_ID";
const PYTHON_JIT_ENV: &str = "PYTHON_JIT";
const PYTHON_GIL_ENV: &str = "PYTHON_GIL";
const PYTHON_TLBC_ENV: &str = "PYTHON_TLBC";
const PYTHON_RUNTIME_POLICY_ENV: &str = "SCRIBER_PYTHON_RUNTIME_MANIFEST";
const PYTHON_RUNTIME_LOCK_SHA256_ENV: &str = "SCRIBER_PYTHON_RUNTIME_LOCK_SHA256";
const PYTHON_RUNTIME_POLICY_MANIFEST: &str = "python-runtime-manifest.json";
// Development builds intentionally use a separate mutex so installed Scriber
// can remain open while the current source tree is being tested. Release builds
// keep the stable product-wide mutex and still enforce exactly one instance.
#[cfg(debug_assertions)]
const SINGLE_INSTANCE_MUTEX_NAME: &str = "Local\\ScriberDesktopSingleInstanceDebug";
#[cfg(not(debug_assertions))]
const SINGLE_INSTANCE_MUTEX_NAME: &str = "Local\\ScriberDesktopSingleInstance";
const YOUTUBE_DEEP_LINK_SCHEME: &str = "scriber";
const YOUTUBE_DEEP_LINK_HOST: &str = "youtube";
const YOUTUBE_DEEP_LINK_PATH: &str = "/transcribe";
const YOUTUBE_DEEP_LINK_VERSION: &str = "1";
const YOUTUBE_DEEP_LINK_MAX_BYTES: usize = 4096;
#[cfg(windows)]
const SINGLE_INSTANCE_DEEP_LINK_MAX_BYTES: u64 = 16 * 1024;
#[cfg(windows)]
const SINGLE_INSTANCE_DEEP_LINK_MAX_AGE_MS: u128 = 2 * 60 * 1000;
const AUTOSTART_REGISTRY_SUBKEY: &str = "Software\\Microsoft\\Windows\\CurrentVersion\\Run";
const AUTOSTART_REGISTRY_VALUE: &str = "Scriber";
const AUTOSTART_USER_CHOICE_FILE: &str = "desktop-autostart-user-choice";
const AUTOSTART_DEFAULT_ENV: &str = "SCRIBER_DESKTOP_AUTOSTART_DEFAULT";
const SHELL_MENU_SMOKE_ACTIONS_ENV: &str = "SCRIBER_TAURI_SMOKE_SHELL_MENU_ACTIONS";
const SHELL_MENU_SMOKE_TRIGGER_FILE_ENV: &str = "SCRIBER_TAURI_SMOKE_SHELL_MENU_TRIGGER_FILE";
const SHELL_MENU_SMOKE_TRIGGER_TIMEOUT_MS_ENV: &str =
    "SCRIBER_TAURI_SMOKE_SHELL_MENU_TRIGGER_TIMEOUT_MS";
const SHELL_MENU_SMOKE_ACTION_DELAY_MS_ENV: &str = "SCRIBER_TAURI_SMOKE_SHELL_MENU_ACTION_DELAY_MS";
const SHELL_MENU_SMOKE_QUIT_BARRIER_FILE_ENV: &str = "SCRIBER_TAURI_SMOKE_QUIT_BARRIER_FILE";
const SHELL_MENU_SMOKE_QUIT_BARRIER_TIMEOUT_MS_ENV: &str =
    "SCRIBER_TAURI_SMOKE_QUIT_BARRIER_TIMEOUT_MS";
const HOTKEY_DISPATCH_DEBOUNCE: Duration = Duration::from_millis(250);

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct BenchmarkHotkeyMarker {
    schema_version: u8,
    marker: &'static str,
    source: &'static str,
    run_id: String,
    sample_id: String,
    process_id: u32,
    qpc_ticks: i64,
    qpc_frequency: i64,
    timestamp_ns: i64,
    #[serde(skip)]
    provider_replay: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum BenchmarkActivationKind {
    Hotkey,
    Button,
}

impl BenchmarkActivationKind {
    fn parse(raw: &str) -> Option<Self> {
        match raw.trim() {
            "hotkey" => Some(Self::Hotkey),
            "button" => Some(Self::Button),
            _ => None,
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::Hotkey => "hotkey",
            Self::Button => "button",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct BenchmarkProviderReplayArm {
    run_id: String,
    sample_id: String,
    activation_kind: BenchmarkActivationKind,
}

#[derive(Debug)]
struct BenchmarkHotkeyState {
    run_id: Option<String>,
}

impl BenchmarkHotkeyState {
    fn from_env() -> Self {
        Self {
            run_id: normalize_benchmark_uuid(
                &env::var(TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV).unwrap_or_default(),
            ),
        }
    }

    fn callback_qpc_snapshot(&self) -> Option<(i64, i64, i64)> {
        self.run_id.as_ref()?;
        query_performance_marker()
    }

    fn capture_callback_marker(
        &self,
        qpc_snapshot: Option<(i64, i64, i64)>,
        provider_replay_allowed: bool,
    ) -> Result<Option<BenchmarkHotkeyMarker>, &'static str> {
        self.capture_activation_marker(
            BenchmarkActivationKind::Hotkey,
            qpc_snapshot,
            provider_replay_allowed,
        )
    }

    fn capture_button_marker(&self) -> Option<BenchmarkHotkeyMarker> {
        self.capture_activation_marker(BenchmarkActivationKind::Button, None, true)
            .ok()
            .flatten()
    }

    fn capture_activation_marker(
        &self,
        activation_kind: BenchmarkActivationKind,
        qpc_snapshot: Option<(i64, i64, i64)>,
        provider_replay_allowed: bool,
    ) -> Result<Option<BenchmarkHotkeyMarker>, &'static str> {
        let Some(run_id) = self.run_id.as_ref() else {
            return Ok(None);
        };
        let Some(pending_sample) =
            take_benchmark_provider_replay_arm(run_id, activation_kind, provider_replay_allowed)
        else {
            return Err("native benchmark activation does not match the armed lane");
        };
        let provider_replay = pending_sample.is_some();
        if activation_kind == BenchmarkActivationKind::Button && !provider_replay {
            return Ok(None);
        }
        if provider_replay
            && activation_kind == BenchmarkActivationKind::Hotkey
            && qpc_snapshot.is_none()
        {
            return Err("native benchmark callback QPC is unavailable");
        }
        let Some((qpc_ticks, qpc_frequency, timestamp_ns)) =
            qpc_snapshot.or_else(query_performance_marker)
        else {
            return if provider_replay {
                Err("native benchmark activation QPC is unavailable")
            } else {
                Ok(None)
            };
        };
        Ok(Some(BenchmarkHotkeyMarker {
            schema_version: 1,
            marker: match activation_kind {
                BenchmarkActivationKind::Hotkey => "hotkey_received",
                BenchmarkActivationKind::Button => "button_received",
            },
            source: match activation_kind {
                BenchmarkActivationKind::Hotkey => "tauri_global_shortcut",
                BenchmarkActivationKind::Button => "tauri_ui_command",
            },
            run_id: run_id.clone(),
            sample_id: pending_sample.unwrap_or_else(|| Uuid::new_v4().simple().to_string()),
            process_id: std::process::id(),
            qpc_ticks,
            qpc_frequency,
            timestamp_ns,
            provider_replay,
        }))
    }
}

fn take_benchmark_provider_replay_arm(
    run_id: &str,
    activation_kind: BenchmarkActivationKind,
    provider_replay_allowed: bool,
) -> Option<Option<String>> {
    let mut pending = lock_unpoisoned(&BENCHMARK_PROVIDER_REPLAY_ARM);
    take_benchmark_provider_replay_arm_from(
        &mut pending,
        run_id,
        activation_kind,
        provider_replay_allowed,
    )
}

fn take_benchmark_provider_replay_arm_from(
    pending: &mut Option<BenchmarkProviderReplayArm>,
    run_id: &str,
    activation_kind: BenchmarkActivationKind,
    provider_replay_allowed: bool,
) -> Option<Option<String>> {
    match pending.as_ref() {
        None => Some(None),
        Some(armed)
            if provider_replay_allowed
                && armed.run_id == run_id
                && armed.activation_kind == activation_kind =>
        {
            let sample_id = armed.sample_id.clone();
            pending.take();
            Some(Some(sample_id))
        }
        Some(_) => None,
    }
}

fn parse_benchmark_provider_replay_arm(
    payload: &Value,
    configured_run_id: Option<String>,
) -> Result<BenchmarkProviderReplayArm, String> {
    let object = payload
        .as_object()
        .ok_or_else(|| "benchmark activation arm must be an object".to_string())?;
    let expected = ["activationKind", "runId", "sampleId"]
        .into_iter()
        .collect::<std::collections::BTreeSet<_>>();
    if object
        .keys()
        .map(String::as_str)
        .collect::<std::collections::BTreeSet<_>>()
        != expected
    {
        return Err("benchmark activation arm contains unsupported fields".to_string());
    }
    let configured =
        configured_run_id.ok_or_else(|| "benchmark activation arm is disabled".to_string())?;
    let run_id = normalize_benchmark_uuid(
        object
            .get("runId")
            .and_then(Value::as_str)
            .unwrap_or_default(),
    )
    .ok_or_else(|| "benchmark activation run id is invalid".to_string())?;
    if run_id != configured {
        return Err("benchmark activation run id does not match this runtime".to_string());
    }
    let sample_id = normalize_benchmark_uuid(
        object
            .get("sampleId")
            .and_then(Value::as_str)
            .unwrap_or_default(),
    )
    .ok_or_else(|| "benchmark activation sample id is invalid".to_string())?;
    let activation_kind = BenchmarkActivationKind::parse(
        object
            .get("activationKind")
            .and_then(Value::as_str)
            .unwrap_or_default(),
    )
    .ok_or_else(|| "benchmark activation kind is invalid".to_string())?;
    Ok(BenchmarkProviderReplayArm {
        run_id,
        sample_id,
        activation_kind,
    })
}

pub(crate) fn arm_benchmark_provider_replay_activation(payload: &Value) -> Result<Value, String> {
    let armed = parse_benchmark_provider_replay_arm(
        payload,
        normalize_benchmark_uuid(&env::var(TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV).unwrap_or_default()),
    )?;
    let activation_kind = armed.activation_kind.as_str();
    *lock_unpoisoned(&BENCHMARK_PROVIDER_REPLAY_ARM) = Some(armed);
    Ok(json!({
        "armed": true,
        "activationKind": activation_kind,
    }))
}

fn normalize_benchmark_uuid(raw: &str) -> Option<String> {
    Uuid::parse_str(raw.trim())
        .ok()
        .filter(|value| !value.is_nil())
        .map(|value| value.simple().to_string())
}

fn benchmark_activation_enabled() -> bool {
    normalize_benchmark_uuid(&env::var(TAURI_HOTKEY_BENCHMARK_RUN_ID_ENV).unwrap_or_default())
        .is_some()
}

fn provider_replay_run_id_for_child(
    raw: &str,
    release_build: bool,
    launch_kind: &str,
) -> Option<String> {
    if !release_build || launch_kind != "sidecar" {
        return None;
    }
    normalize_benchmark_uuid(raw)
}

#[cfg(windows)]
fn query_performance_marker() -> Option<(i64, i64, i64)> {
    let mut ticks = 0_i64;
    let mut frequency = 0_i64;
    unsafe {
        if QueryPerformanceCounter(&mut ticks) == 0
            || QueryPerformanceFrequency(&mut frequency) == 0
        {
            return None;
        }
    }
    if ticks <= 0 || frequency <= 0 {
        return None;
    }
    let timestamp_ns = ((i128::from(ticks) * 1_000_000_000_i128) / i128::from(frequency))
        .try_into()
        .ok()?;
    Some((ticks, frequency, timestamp_ns))
}

#[cfg(not(windows))]
fn query_performance_marker() -> Option<(i64, i64, i64)> {
    None
}

fn lock_unpoisoned<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    match mutex.lock() {
        Ok(guard) => guard,
        Err(poisoned) => {
            mutex.clear_poison();
            poisoned.into_inner()
        }
    }
}
const NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS: u64 = 1000;
const NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL: Duration = Duration::from_secs(900);
const MAIN_WINDOW_LABEL: &str = "main";
const MAIN_WINDOW_BROWSER_ARGS: &str =
    "--disable-features=msWebOOUI,msPdfOOUI,msSmartScreenProtection,BackForwardCache,SpareRendererForSitePerProcess";
static EXPLICIT_SHELL_EXIT_REQUESTED: AtomicBool = AtomicBool::new(false);
const TRAY_ID: &str = "scriber-tray";
const TRAY_PANEL_LABEL: &str = "tray-panel";
const TRAY_STATUS_EVENT: &str = "scriber-tray-status";
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_OPENED_EVENT: &str = "scriber-tray-opened";
const TRAY_NAVIGATE_EVENT: &str = "scriber-navigate";
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_WIDTH: f64 = 386.0;
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_HEIGHT: f64 = 668.0;
#[cfg_attr(not(test), allow(dead_code))]
const TRAY_PANEL_MARGIN: f64 = 14.0;
const MENU_ITEM_SHOW_WINDOW: &str = "scriber-show-window";
const MENU_ITEM_START_LIVE: &str = "scriber-start-live";
const MENU_ITEM_YOUTUBE: &str = "scriber-open-youtube";
const MENU_ITEM_FILE: &str = "scriber-open-file";
const MENU_ITEM_SETTINGS: &str = "scriber-open-settings";
const MENU_ITEM_INSTALL_UPDATE: &str = "scriber-install-update";
const MENU_ITEM_RESTART_BACKEND: &str = "scriber-restart-backend";
const MENU_ITEM_REFRESH_RECENT: &str = "scriber-refresh-recent";
const MENU_ITEM_QUIT: &str = "scriber-quit";
const MENU_ITEM_COPY_TRANSCRIPT_PREFIX: &str = "scriber-copy-transcript-";
const MIN_MAIN_WINDOW_VISIBLE_PX: i32 = 96;
const TRAY_RECENT_TRANSCRIPT_LIMIT: usize = 5;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x08000000;

#[derive(Debug, Default)]
struct TrayState {
    inner: Mutex<TrayStatusInner>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum UiLocale {
    De,
    En,
}

impl UiLocale {
    fn parse(value: &str) -> Result<Self, String> {
        match value.trim().to_ascii_lowercase().as_str() {
            "de" => Ok(Self::De),
            "en" => Ok(Self::En),
            _ => Err("unsupported interface locale".to_string()),
        }
    }
}

#[derive(Debug)]
struct UiLocaleState {
    inner: Mutex<UiLocale>,
}

impl Default for UiLocaleState {
    fn default() -> Self {
        Self {
            inner: Mutex::new(UiLocale::En),
        }
    }
}

#[derive(Debug, Clone)]
struct TrayStatusInner {
    recording_active: bool,
    recording_mode: String,
    update_available: bool,
    update_installing: bool,
    update_version: Option<String>,
    update_message: String,
}

impl Default for TrayStatusInner {
    fn default() -> Self {
        Self {
            recording_active: false,
            recording_mode: "idle".to_string(),
            update_available: false,
            update_installing: false,
            update_version: None,
            update_message: String::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
pub struct TrayStatus {
    recording_active: bool,
    recording_mode: String,
    update_available: bool,
    update_installing: bool,
    update_version: Option<String>,
    update_message: String,
}

impl From<&TrayStatusInner> for TrayStatus {
    fn from(value: &TrayStatusInner) -> Self {
        Self {
            recording_active: value.recording_active,
            recording_mode: value.recording_mode.clone(),
            update_available: value.update_available,
            update_installing: value.update_installing,
            update_version: value.update_version.clone(),
            update_message: value.update_message.clone(),
        }
    }
}

impl TrayState {
    fn update(&self, update: impl FnOnce(&mut TrayStatusInner)) -> (TrayStatus, bool) {
        let mut inner = lock_unpoisoned(&self.inner);
        let previous = TrayStatus::from(&*inner);
        update(&mut inner);
        let status = TrayStatus::from(&*inner);
        let changed = status != previous;
        (status, changed)
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TrayUpdateStatusInput {
    available: bool,
    installing: bool,
    version: Option<String>,
    message: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BackendStatus {
    base_url: String,
    running: bool,
    ready: bool,
    starting: bool,
    managed: bool,
    #[serde(skip_serializing)]
    pid: Option<u32>,
    message: String,
    runtime_mode: String,
    launch_kind: String,
}

#[derive(Default)]
struct BackendStatusChangeTracker {
    previous: Option<BackendStatus>,
}

impl BackendStatusChangeTracker {
    fn observe(&mut self, status: &BackendStatus) -> bool {
        let unchanged = self.previous.as_ref().is_some_and(|previous| {
            previous.ready == status.ready
                && previous.running == status.running
                && previous.starting == status.starting
                && previous.base_url == status.base_url
        });
        if unchanged {
            return false;
        }
        self.previous = Some(status.clone());
        true
    }
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BackendAccess {
    base_url: String,
    session_token: String,
    benchmark_activation_enabled: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ShellMenuSmokeAction {
    ShowWindow,
    CopyRecent,
    HotkeyPress,
    HotkeyRelease,
    OverlayInitializing,
    OverlayRecording,
    OverlayTranscribing,
    OverlayHide,
    Quit,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopAutostartStatus {
    enabled: bool,
    available: bool,
    message: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct DesktopHotkeyStatus {
    registered: bool,
    available: bool,
    hotkey: String,
    post_processing_hotkey: String,
    meeting_hotkey: String,
    mode: String,
    message: String,
    capture_suspended: bool,
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct PendingNavigation {
    navigation_id: u64,
    path: String,
}

#[derive(Default)]
struct PendingNavigationStateInner {
    next_navigation_id: u64,
    pending: Option<PendingNavigation>,
}

#[derive(Default)]
struct PendingNavigationState {
    inner: Mutex<PendingNavigationStateInner>,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct YoutubeDeepLinkRequest {
    video_id: String,
    title: Option<String>,
    channel: Option<String>,
}

#[cfg(windows)]
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase")]
struct SingleInstanceDeepLinkEnvelope {
    created_at_ms: u128,
    request: YoutubeDeepLinkRequest,
}

impl PendingNavigationState {
    fn queue(&self, path: &str) -> PendingNavigation {
        let mut state = lock_unpoisoned(&self.inner);
        state.next_navigation_id = state.next_navigation_id.wrapping_add(1).max(1);
        let navigation = PendingNavigation {
            navigation_id: state.next_navigation_id,
            path: path.to_string(),
        };
        state.pending = Some(navigation.clone());
        navigation
    }

    fn pending(&self) -> Option<PendingNavigation> {
        lock_unpoisoned(&self.inner).pending.clone()
    }

    fn acknowledge(&self, navigation_id: u64) -> bool {
        let mut state = lock_unpoisoned(&self.inner);
        if state.pending.as_ref().map(|item| item.navigation_id) == Some(navigation_id) {
            state.pending = None;
            true
        } else {
            false
        }
    }
}

struct BackendLaunchConfig {
    resource_dir: Option<PathBuf>,
    app_version: String,
}

struct BackendState {
    base_url: String,
    port: u16,
    child: Option<Child>,
    job: Option<BackendJob>,
    started_at: Option<Instant>,
    unhealthy_since: Option<Instant>,
    last_ready_at: Option<Instant>,
    message: String,
    launch_kind: String,
    launch_config: Option<BackendLaunchConfig>,
    session_token: String,
    shell_ipc_config: Option<shell_ipc::ShellIpcConfig>,
    /// Generation of the termination currently running outside the state lock.
    /// While set, the managed child has been detached for a blocking stop and no
    /// caller may probe, attach to, or spawn a backend on this shell's port.
    terminating: Option<u64>,
    termination_generation: u64,
}

/// Ownership detached from `BackendState` so the blocking stop/wait/audio-drain
/// work can run without holding `BackendManager.state`.
struct ManagedBackendTermination {
    child: Option<Child>,
    job: Option<BackendJob>,
    access: BackendAccess,
}

type BackendTerminator = Arc<dyn Fn(ManagedBackendTermination) + Send + Sync>;

#[cfg(windows)]
struct BackendJob {
    handle: HANDLE,
}

#[cfg(windows)]
unsafe impl Send for BackendJob {}

#[cfg(windows)]
impl Drop for BackendJob {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                let _ = CloseHandle(self.handle);
            }
        }
    }
}

#[cfg(not(windows))]
struct BackendJob;

#[cfg(windows)]
pub struct SingleInstanceGuard {
    handle: HANDLE,
    show_event: HANDLE,
    started_at_ms: u128,
}

#[cfg(windows)]
unsafe impl Send for SingleInstanceGuard {}

#[cfg(windows)]
unsafe impl Sync for SingleInstanceGuard {}

#[cfg(windows)]
impl Drop for SingleInstanceGuard {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                let _ = ReleaseMutex(self.handle);
                let _ = CloseHandle(self.handle);
            }
            if !self.show_event.is_null() {
                let _ = CloseHandle(self.show_event);
            }
        }
    }
}

#[cfg(not(windows))]
pub struct SingleInstanceGuard;

struct DesktopHotkeyState {
    inner: Mutex<DesktopHotkeyStateInner>,
    registration: Mutex<()>,
    #[cfg(windows)]
    remote: Mutex<Option<(Vec<String>, remote_hotkey::Monitor)>>,
}

struct NativeDeviceEventsState {
    handle: Mutex<Option<audio_devices::NativeDeviceEventMonitorHandle>>,
}

impl NativeDeviceEventsState {
    fn new() -> Self {
        Self {
            handle: Mutex::new(None),
        }
    }

    fn set_handle(&self, handle: Option<audio_devices::NativeDeviceEventMonitorHandle>) {
        *lock_unpoisoned(&self.handle) = handle;
    }
}

struct ShellIpcState {
    config: shell_ipc::ShellIpcConfig,
    handle: Mutex<Option<shell_ipc::ShellIpcServerHandle>>,
}

impl ShellIpcState {
    fn new(
        config: shell_ipc::ShellIpcConfig,
        handle: Option<shell_ipc::ShellIpcServerHandle>,
    ) -> Self {
        Self {
            config,
            handle: Mutex::new(handle),
        }
    }

    fn config(&self) -> shell_ipc::ShellIpcConfig {
        self.config.clone()
    }

    fn is_running(&self) -> bool {
        lock_unpoisoned(&self.handle).is_some()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
struct PushToTalkIntent {
    gesture_id: String,
    revision: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct DesktopHotkeyAction {
    path: &'static str,
    push_to_talk: Option<PushToTalkIntent>,
}

impl DesktopHotkeyAction {
    fn request_body(&self, mut body: Option<Value>) -> Option<Value> {
        if let Some(intent) = &self.push_to_talk {
            let payload = body.get_or_insert_with(|| json!({}));
            payload["pushToTalk"] = json!(intent);
        }
        body
    }
}

struct DesktopHotkeyStateInner {
    registered_hotkey: Option<String>,
    registered_hotkey_id: Option<u32>,
    post_processing_hotkey: Option<String>,
    post_processing_hotkey_id: Option<u32>,
    post_processing_enabled: bool,
    meeting_hotkey: Option<String>,
    meeting_hotkey_id: Option<u32>,
    mode: String,
    available: bool,
    message: String,
    last_dispatched_at: Option<Instant>,
    capture_suspended: bool,
    push_to_talk_gesture: Option<(u32, String)>,
    push_to_talk_revision: u64,
}

impl DesktopHotkeyStateInner {
    fn push_to_talk_intent(&mut self, gesture_id: String) -> PushToTalkIntent {
        // QPC is shared across Windows processes, so restarting only the shell
        // cannot make a new gesture older than an in-flight request. The local
        // counter also makes edges strict when clock samples are identical.
        let clock_revision = query_performance_marker()
            .and_then(|(_, _, timestamp_ns)| u64::try_from(timestamp_ns).ok())
            .unwrap_or_else(|| {
                SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_nanos()
                    .min(u128::from(u64::MAX)) as u64
            });
        self.push_to_talk_revision =
            clock_revision.max(self.push_to_talk_revision.saturating_add(1));
        PushToTalkIntent {
            gesture_id,
            revision: self.push_to_talk_revision,
        }
    }
}

impl DesktopHotkeyState {
    fn new() -> Self {
        Self {
            registration: Mutex::new(()),
            #[cfg(windows)]
            remote: Mutex::new(None),
            inner: Mutex::new(DesktopHotkeyStateInner {
                registered_hotkey: None,
                registered_hotkey_id: None,
                post_processing_hotkey: None,
                post_processing_hotkey_id: None,
                post_processing_enabled: false,
                meeting_hotkey: None,
                meeting_hotkey_id: None,
                mode: "toggle".to_string(),
                available: false,
                message: "Global hotkey not initialized".to_string(),
                last_dispatched_at: None,
                capture_suspended: false,
                push_to_talk_gesture: None,
                push_to_talk_revision: 0,
            }),
        }
    }

    fn status(&self) -> DesktopHotkeyStatus {
        let state = lock_unpoisoned(&self.inner);
        DesktopHotkeyStatus {
            registered: state.registered_hotkey.is_some(),
            available: state.available,
            hotkey: state.registered_hotkey.clone().unwrap_or_default(),
            post_processing_hotkey: state.post_processing_hotkey.clone().unwrap_or_default(),
            meeting_hotkey: state.meeting_hotkey.clone().unwrap_or_default(),
            mode: state.mode.clone(),
            message: state.message.clone(),
            capture_suspended: state.capture_suspended,
        }
    }

    fn set_registered(
        &self,
        hotkey: String,
        post_processing_hotkey: String,
        post_processing_enabled: bool,
        meeting_hotkey: String,
        mode: String,
        message: String,
    ) {
        let mut state = lock_unpoisoned(&self.inner);
        let post_processing_enabled = post_processing_enabled
            && !post_processing_hotkey.is_empty()
            && post_processing_hotkey != hotkey;
        state.registered_hotkey_id = shortcut_id_for_hotkey(&hotkey);
        state.registered_hotkey = Some(hotkey.clone());
        state.post_processing_hotkey_id = if post_processing_enabled {
            shortcut_id_for_hotkey(&post_processing_hotkey)
        } else {
            None
        };
        state.post_processing_hotkey = if post_processing_enabled {
            Some(post_processing_hotkey)
        } else {
            None
        };
        state.post_processing_enabled = post_processing_enabled;
        let meeting_enabled = !meeting_hotkey.is_empty()
            && meeting_hotkey != hotkey
            && state.post_processing_hotkey.as_deref() != Some(meeting_hotkey.as_str());
        state.meeting_hotkey_id = if meeting_enabled {
            shortcut_id_for_hotkey(&meeting_hotkey)
        } else {
            None
        };
        state.meeting_hotkey = if meeting_enabled {
            Some(meeting_hotkey)
        } else {
            None
        };
        state.mode = mode;
        state.available = true;
        state.message = message;
        state.capture_suspended = false;
        state.last_dispatched_at = None;
    }

    fn is_registered_config(
        &self,
        hotkey: &str,
        post_processing_hotkey: &str,
        post_processing_enabled: bool,
        meeting_hotkey: &str,
        mode: &str,
    ) -> bool {
        let state = lock_unpoisoned(&self.inner);
        state.available
            && !state.capture_suspended
            && state.registered_hotkey.as_deref() == Some(hotkey)
            && state.post_processing_hotkey.as_deref()
                == if post_processing_enabled
                    && !post_processing_hotkey.is_empty()
                    && post_processing_hotkey != hotkey
                {
                    Some(post_processing_hotkey)
                } else {
                    None
                }
            && state.mode == mode
            && state.meeting_hotkey.as_deref()
                == if !meeting_hotkey.is_empty()
                    && meeting_hotkey != hotkey
                    && state.post_processing_hotkey.as_deref() != Some(meeting_hotkey)
                {
                    Some(meeting_hotkey)
                } else {
                    None
                }
    }

    fn set_unregistered(&self, mode: String, available: bool, message: String) {
        self.stop_remote();
        let mut state = lock_unpoisoned(&self.inner);
        state.registered_hotkey = None;
        state.registered_hotkey_id = None;
        state.post_processing_hotkey = None;
        state.post_processing_hotkey_id = None;
        state.post_processing_enabled = false;
        state.meeting_hotkey = None;
        state.meeting_hotkey_id = None;
        state.mode = mode;
        state.available = available;
        state.message = message;
        state.last_dispatched_at = None;
    }

    fn is_capture_suspended(&self) -> bool {
        lock_unpoisoned(&self.inner).capture_suspended
    }

    fn set_capture_suspended(&self, suspended: bool, message: String) {
        if suspended {
            self.stop_remote();
        }
        let mut state = lock_unpoisoned(&self.inner);
        state.capture_suspended = suspended;
        state.available = true;
        state.message = message;
        if suspended {
            state.registered_hotkey = None;
            state.registered_hotkey_id = None;
            state.post_processing_hotkey = None;
            state.post_processing_hotkey_id = None;
            state.post_processing_enabled = false;
            state.meeting_hotkey = None;
            state.meeting_hotkey_id = None;
            state.last_dispatched_at = None;
        }
    }

    fn stop_remote(&self) {
        #[cfg(windows)]
        {
            lock_unpoisoned(&self.remote).take();
        }
    }

    fn configure_remote<R: Runtime>(
        &self,
        app: &AppHandle<R>,
        enabled: bool,
    ) -> Result<(), String> {
        #[cfg(windows)]
        {
            let status = self.status();
            let shortcuts = if enabled && status.registered && !status.capture_suspended {
                [status.hotkey, status.post_processing_hotkey]
                    .into_iter()
                    .filter(|s| !s.is_empty())
                    .collect::<Vec<_>>()
            } else {
                Vec::new()
            };
            let mut remote = lock_unpoisoned(&self.remote);
            if remote
                .as_ref()
                .is_some_and(|(existing, _)| *existing == shortcuts)
            {
                return Ok(());
            }
            remote.take();
            if !shortcuts.is_empty() {
                let app = app.clone();
                let monitor = remote_hotkey::Monitor::start(&shortcuts, move |id, pressed| {
                    handle_shortcut_id_event(
                        &app,
                        id,
                        if pressed {
                            ShortcutState::Pressed
                        } else {
                            ShortcutState::Released
                        },
                    );
                })?;
                *remote = Some((shortcuts, monitor));
            }
        }
        #[cfg(not(windows))]
        let _ = (app, enabled);
        Ok(())
    }

    fn action_for_event(
        &self,
        shortcut_id: u32,
        event_state: ShortcutState,
        now: Instant,
    ) -> Option<DesktopHotkeyAction> {
        let mut state = lock_unpoisoned(&self.inner);
        // Preserve the admitted press across hotkey re-registration or mode
        // changes. A late release must still fence that exact gesture.
        if matches!(event_state, ShortcutState::Released)
            && state
                .push_to_talk_gesture
                .as_ref()
                .is_some_and(|(id, _)| *id == shortcut_id)
        {
            let (_, gesture_id) = state.push_to_talk_gesture.take().unwrap();
            let intent = state.push_to_talk_intent(gesture_id);
            return Some(DesktopHotkeyAction {
                path: "/api/live-mic/stop-request",
                push_to_talk: Some(intent),
            });
        }
        if state.capture_suspended {
            return None;
        }
        let is_primary = state.registered_hotkey_id == Some(shortcut_id);
        let is_post_processing = state.post_processing_enabled
            && state.post_processing_hotkey_id == Some(shortcut_id)
            && state.registered_hotkey_id != Some(shortcut_id);
        let is_meeting = state.meeting_hotkey_id == Some(shortcut_id)
            && state.registered_hotkey_id != Some(shortcut_id)
            && state.post_processing_hotkey_id != Some(shortcut_id);
        if !is_primary && !is_post_processing && !is_meeting {
            return None;
        }
        match event_state {
            ShortcutState::Pressed => {
                if state
                    .last_dispatched_at
                    .map(|last| now.duration_since(last) < HOTKEY_DISPATCH_DEBOUNCE)
                    .unwrap_or(false)
                {
                    return None;
                }
                if is_primary
                    && state.mode == "push_to_talk"
                    && state
                        .push_to_talk_gesture
                        .as_ref()
                        .is_some_and(|(id, _)| *id == shortcut_id)
                {
                    return None;
                }
                state.last_dispatched_at = Some(now);
                let path = if is_meeting {
                    MEETING_HOTKEY_BACKEND_PATH
                } else if is_post_processing {
                    "/api/live-mic/toggle-post-processing"
                } else if state.mode == "push_to_talk" {
                    "/api/live-mic/start"
                } else {
                    "/api/live-mic/toggle"
                };
                let push_to_talk = if path == "/api/live-mic/start" {
                    let gesture_id = Uuid::new_v4().to_string();
                    state.push_to_talk_gesture = Some((shortcut_id, gesture_id.clone()));
                    Some(state.push_to_talk_intent(gesture_id))
                } else {
                    None
                };
                Some(DesktopHotkeyAction { path, push_to_talk })
            }
            ShortcutState::Released => None,
        }
    }
}

#[derive(Default)]
struct NativeDeviceObserveOnlyLogState {
    observed_count: u64,
    last_logged_at: Option<Instant>,
}

impl NativeDeviceObserveOnlyLogState {
    fn maybe_summary(
        &mut self,
        event: &audio_devices::NativeDeviceEvent,
        now: Instant,
    ) -> Option<String> {
        self.observed_count = self.observed_count.saturating_add(1);
        let count_due = self.observed_count == 1
            || self
                .observed_count
                .is_multiple_of(NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS);
        let time_due = self
            .last_logged_at
            .map(|last| now.duration_since(last) >= NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL)
            .unwrap_or(true);
        if !count_due && !time_due {
            return None;
        }
        self.last_logged_at = Some(now);
        Some(format!(
            "native device events observed summary mode=observe-only count={} last_kind={} flow={} role={} endpoint_hash={}",
            self.observed_count, event.event_kind, event.flow, event.role, event.endpoint_id_hash
        ))
    }
}

#[cfg(windows)]
struct RegistryKey {
    handle: HKEY,
}

#[cfg(windows)]
impl Drop for RegistryKey {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                let _ = RegCloseKey(self.handle);
            }
        }
    }
}

pub struct BackendManager {
    state: Mutex<BackendState>,
    /// Blocking stop/wait/audio-drain phase. Production uses
    /// `terminate_managed_child`; tests inject a gated seam.
    terminator: BackendTerminator,
}

/// Clears `BackendState.terminating` exactly once. `finish` does it while
/// keeping the lock for the caller's follow-up decision (for example the
/// replacement spawn), so no other caller can observe an idle, childless state
/// and spawn a duplicate backend in between. If the blocking phase panics or
/// returns early, `Drop` performs the same cleanup so `terminating` can never
/// remain stuck.
struct BackendTerminationGuard<'a> {
    manager: &'a BackendManager,
    generation: u64,
    armed: bool,
}

impl<'a> BackendTerminationGuard<'a> {
    fn finish(mut self) -> MutexGuard<'a, BackendState> {
        self.armed = false;
        let mut state = lock_unpoisoned(&self.manager.state);
        finish_managed_termination(&mut state, self.generation);
        state
    }
}

impl Drop for BackendTerminationGuard<'_> {
    fn drop(&mut self) {
        if self.armed {
            let mut state = lock_unpoisoned(&self.manager.state);
            finish_managed_termination(&mut state, self.generation);
        }
    }
}

impl BackendManager {
    fn new(shell_ipc_config: Option<shell_ipc::ShellIpcConfig>) -> Self {
        Self::with_terminator(shell_ipc_config, Arc::new(terminate_managed_child))
    }

    fn with_terminator(
        shell_ipc_config: Option<shell_ipc::ShellIpcConfig>,
        terminator: BackendTerminator,
    ) -> Self {
        Self {
            terminator,
            state: Mutex::new(BackendState {
                base_url: base_url(DEFAULT_PORT),
                port: DEFAULT_PORT,
                child: None,
                job: None,
                started_at: None,
                unhealthy_since: None,
                last_ready_at: None,
                message: "Backend is waiting for desktop setup".to_string(),
                launch_kind: "none".to_string(),
                launch_config: None,
                session_token: resolve_session_token(),
                shell_ipc_config,
                terminating: None,
                termination_generation: 0,
            }),
        }
    }

    /// Detaches the managed child under the caller's lock, releases the lock
    /// for the blocking stop (graceful HTTP shutdown, child wait, kill path,
    /// and both audio-sidecar drains), then re-acquires it to finalize. The
    /// returned guard is held across finalization, so the caller decides the
    /// next step (normally the replacement spawn) atomically.
    ///
    /// Callers must have checked `state.terminating.is_none()` under the same
    /// lock; at most one termination runs at a time.
    fn stop_managed_child_outside_lock<'a>(
        &'a self,
        mut state: MutexGuard<'a, BackendState>,
        message: &str,
    ) -> MutexGuard<'a, BackendState> {
        let (termination, generation) = begin_managed_termination(&mut state, message);
        let guard = BackendTerminationGuard {
            manager: self,
            generation,
            armed: true,
        };
        drop(state);
        (self.terminator)(termination);
        guard.finish()
    }

    fn configure_launch(
        &self,
        app_version: String,
        resource_dir: Option<PathBuf>,
    ) -> Result<(), &'static str> {
        let mut state = lock_unpoisoned(&self.state);
        if state.launch_config.is_some() {
            return Err("Backend launch is already configured");
        }
        state.launch_config = Some(BackendLaunchConfig {
            app_version,
            resource_dir,
        });
        state.message = "Backend not started".to_string();
        Ok(())
    }

    fn is_configured(&self) -> bool {
        lock_unpoisoned(&self.state).launch_config.is_some()
    }

    fn base_url(&self) -> String {
        lock_unpoisoned(&self.state).base_url.clone()
    }

    fn fast_ready_access(&self) -> Option<BackendAccess> {
        let mut state = lock_unpoisoned(&self.state);
        if state.launch_config.is_none()
            || state.terminating.is_some()
            || state.unhealthy_since.is_some()
            || state.last_ready_at.is_none()
        {
            return None;
        }
        refresh_child_state(&mut state);
        if state.child.is_none() && force_managed_backend() {
            state.last_ready_at = None;
            return None;
        }
        Some(BackendAccess {
            base_url: state.base_url.clone(),
            session_token: state.session_token.clone(),
            benchmark_activation_enabled: benchmark_activation_enabled(),
        })
    }

    fn access(&self) -> BackendAccess {
        let state = lock_unpoisoned(&self.state);
        BackendAccess {
            base_url: state.base_url.clone(),
            session_token: state.session_token.clone(),
            benchmark_activation_enabled: benchmark_activation_enabled(),
        }
    }

    fn ensure_started(&self) -> BackendStatus {
        // Phase 1: snapshot under lock, then release before the blocking health check.
        let (port, force_managed, child_pid, access) = {
            let mut state = lock_unpoisoned(&self.state);
            if state.launch_config.is_none() {
                return status_from_state(&state, false);
            }
            if state.terminating.is_some() {
                // A replacement is already in flight; never probe the dying
                // process or spawn a second backend on the same port.
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            (
                state.port,
                force_managed_backend(),
                state.child.as_ref().map(Child::id),
                BackendAccess {
                    base_url: state.base_url.clone(),
                    session_token: state.session_token.clone(),
                    benchmark_activation_enabled: benchmark_activation_enabled(),
                },
            )
        };

        // Phase 2: blocking probes outside the lock. A public health response alone
        // cannot prove that an existing process belongs to this shell instance: a
        // stale Scriber backend can occupy the default port with a different token.
        // Skip the blocking TCP probe on cold start when we are forced to spawn our
        // own managed child and none exists yet.
        let health = if child_pid.is_none() && force_managed {
            false
        } else {
            health_ready(port)
        };
        let authenticated = if health && child_pid.is_none() && !force_managed {
            authenticated_backend_ready(&access)
        } else {
            true
        };
        let ready =
            backend_ready_for_snapshot(health, authenticated, child_pid.is_some(), force_managed);

        // Phase 3: relock and decide, guarding against port changes while unlocked.
        {
            let mut state = lock_unpoisoned(&self.state);
            if state.terminating.is_some() {
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            let current_child_pid = state.child.as_ref().map(Child::id);
            if ready
                && backend_snapshot_identity_matches(port, state.port, child_pid, current_child_pid)
            {
                state.started_at = None;
                state.unhealthy_since = None;
                state.last_ready_at = Some(Instant::now());
                state.message = if state.child.is_some() {
                    "Managed backend is ready".to_string()
                } else {
                    "Attached to existing backend".to_string()
                };
                return status_from_state(&state, true);
            }
            if state.child.is_some() {
                let now = Instant::now();
                if state.started_at.is_some() {
                    if managed_backend_start_timed_out(state.started_at, now) {
                        state = self.stop_managed_child_outside_lock(
                            state,
                            "Managed backend startup timed out; restarting",
                        );
                    } else {
                        state.message = "Managed backend is starting".to_string();
                        return status_from_state(&state, false);
                    }
                } else {
                    let unhealthy_since = *state.unhealthy_since.get_or_insert(now);
                    state.last_ready_at = None;
                    if managed_backend_unhealthy_timed_out(Some(unhealthy_since), now) {
                        write_shell_log("managed backend remained unhealthy; restarting");
                        state = self.stop_managed_child_outside_lock(
                            state,
                            "Managed backend remained unresponsive; restarting",
                        );
                    } else {
                        state.message =
                            "Managed backend is not responding; recovery pending".to_string();
                        return status_from_state(&state, false);
                    }
                }
            }

            let new_port = select_backend_port(state.port);
            start_managed_backend(&mut state, new_port, "Managed backend process started")
        }
    }

    fn status(&self) -> BackendStatus {
        // Phase 1: snapshot under lock.
        let (port, force_managed, child_pid, access) = {
            let mut state = lock_unpoisoned(&self.state);
            if state.launch_config.is_none() {
                return status_from_state(&state, false);
            }
            if state.terminating.is_some() {
                // The detached, still-exiting process may answer health with
                // this shell's token; it must not be mistaken for an external
                // backend.
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            (
                state.port,
                force_managed_backend(),
                state.child.as_ref().map(Child::id),
                BackendAccess {
                    base_url: state.base_url.clone(),
                    session_token: state.session_token.clone(),
                    benchmark_activation_enabled: benchmark_activation_enabled(),
                },
            )
        };

        // Phase 2: blocking probes outside the lock (up to a bounded local timeout).
        let health = health_ready(port);
        let authenticated = if health && child_pid.is_none() && !force_managed {
            authenticated_backend_ready(&access)
        } else {
            true
        };
        let snapshot_ready =
            backend_ready_for_snapshot(health, authenticated, child_pid.is_some(), force_managed);

        // Phase 3: relock and compute status.
        {
            let mut state = lock_unpoisoned(&self.state);
            if state.terminating.is_some() {
                return status_from_state(&state, false);
            }
            refresh_child_state(&mut state);
            let ready = snapshot_ready
                && backend_snapshot_identity_matches(
                    port,
                    state.port,
                    child_pid,
                    state.child.as_ref().map(Child::id),
                );
            if ready {
                state.started_at = None;
                state.unhealthy_since = None;
                if state.child.is_none() {
                    state.message = "Attached to existing backend".to_string();
                }
            } else if !ready
                && state.child.is_some()
                && state.started_at.is_some()
                && managed_backend_start_timed_out(state.started_at, Instant::now())
            {
                state.message = "Managed backend startup timed out".to_string();
            } else if !ready && state.child.is_some() && state.started_at.is_none() {
                state.unhealthy_since.get_or_insert_with(Instant::now);
                state.message = "Managed backend is not responding; recovery pending".to_string();
            }
            status_from_state(&state, ready)
        }
    }

    fn restart(&self) -> Result<BackendStatus, String> {
        // Phase 1: snapshot under lock.
        let (port, access) = {
            let mut state = lock_unpoisoned(&self.state);
            if state.launch_config.is_none() {
                return Err(state.message.clone());
            }
            if state.terminating.is_some() {
                // Coalesce with the replacement already in flight.
                return Ok(status_from_state(&state, false));
            }
            refresh_child_state(&mut state);
            (
                state.port,
                BackendAccess {
                    base_url: state.base_url.clone(),
                    session_token: state.session_token.clone(),
                    benchmark_activation_enabled: benchmark_activation_enabled(),
                },
            )
        };

        // Phase 2: an external backend must answer with this shell's token. A
        // public health response from a stale process must not block recovery.
        let appears_external =
            !force_managed_backend() && health_ready(port) && authenticated_backend_ready(&access);

        // Phase 3: relock and act.
        let mut state = lock_unpoisoned(&self.state);
        if state.terminating.is_some() {
            return Ok(status_from_state(&state, false));
        }
        refresh_child_state(&mut state);
        // Guard: only reject if the port hasn't changed and we still have no managed child.
        if state.child.is_none() && appears_external && state.port == port {
            let message =
                "Cannot restart backend because the current backend is external".to_string();
            state.message = message.clone();
            return Err(message);
        }

        let mut state =
            self.stop_managed_child_outside_lock(state, "Managed backend is restarting");
        let new_port = select_backend_port(state.port);
        let status = start_managed_backend(&mut state, new_port, "Managed backend restarted");
        if status.managed {
            Ok(status)
        } else {
            Err(state.message.clone())
        }
    }
}

impl Drop for BackendManager {
    fn drop(&mut self) {
        let state = lock_unpoisoned(&self.state);
        if state.terminating.is_some() {
            // Unreachable while `&mut self` is held, but never start a second
            // termination of an already detached child.
            return;
        }
        drop(self.stop_managed_child_outside_lock(state, "Managed backend is stopping"));
    }
}

#[tauri::command]
fn get_backend_base_url(manager: tauri::State<'_, BackendManager>) -> String {
    manager.base_url()
}

/// Runs supervisor work that can block (health probes, process stop/wait,
/// audio-sidecar drains, backend HTTP, shortcut re-registration) on Tauri's
/// blocking pool. Synchronous `#[tauri::command]` handlers execute on the main
/// UI thread; blocking there froze the window/tray and starved overlay
/// `run_on_main_thread` dispatches during backend recovery.
async fn run_blocking_desktop_command<T, F>(label: &'static str, work: F) -> Result<T, String>
where
    T: Send + 'static,
    F: FnOnce() -> T + Send + 'static,
{
    tauri::async_runtime::spawn_blocking(work)
        .await
        .map_err(|err| {
            write_shell_log(&format!("desktop command {label} worker failed: {err}"));
            format!("{label} failed")
        })
}

// The `Ok` payload of each async command below serializes exactly like the
// former synchronous return value, so the frontend `invoke<T>` contract is
// unchanged. `Err` is reachable only if the blocking worker itself panics.
#[tauri::command]
async fn get_backend_access(app: AppHandle) -> Result<BackendAccess, String> {
    run_blocking_desktop_command("get_backend_access", move || {
        app.state::<BackendManager>().access()
    })
    .await
}

#[tauri::command]
fn capture_benchmark_button_marker(
    state: tauri::State<'_, BenchmarkHotkeyState>,
) -> Option<BenchmarkHotkeyMarker> {
    state.capture_button_marker()
}

#[tauri::command]
fn native_overlay_renderer_ready() -> serde_json::Value {
    native_overlay::mark_renderer_ready()
}

#[tauri::command]
async fn backend_status(app: AppHandle) -> Result<BackendStatus, String> {
    run_blocking_desktop_command("backend_status", move || {
        app.state::<BackendManager>().status()
    })
    .await
}

#[tauri::command]
async fn ensure_backend_running(app: AppHandle) -> Result<BackendStatus, String> {
    run_blocking_desktop_command("ensure_backend_running", move || {
        app.state::<BackendManager>().ensure_started()
    })
    .await
}

#[tauri::command]
async fn restart_backend(app: AppHandle) -> Result<BackendStatus, String> {
    run_blocking_desktop_command("restart_backend", move || {
        let manager = app.state::<BackendManager>();
        if !manager.is_configured() {
            return Err("Backend is waiting for desktop setup".to_string());
        }
        let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("backendRestartCommand");
        if stopped > 0 {
            write_shell_log(&format!(
                "stopped {stopped} audio sidecar(s) before backend restart command"
            ));
        }
        manager.restart()
    })
    .await?
}

#[tauri::command]
fn get_desktop_autostart() -> DesktopAutostartStatus {
    desktop_autostart_status()
}

#[tauri::command]
fn set_desktop_autostart(app: AppHandle, enabled: bool) -> Result<DesktopAutostartStatus, String> {
    set_desktop_autostart_enabled(enabled)?;
    persist_desktop_autostart_user_choice(&app, enabled);
    Ok(desktop_autostart_status())
}

#[tauri::command]
fn global_hotkey_status(hotkey_state: tauri::State<'_, DesktopHotkeyState>) -> DesktopHotkeyStatus {
    hotkey_state.status()
}

#[tauri::command]
fn navigation_listener_ready(
    navigation_state: tauri::State<'_, PendingNavigationState>,
) -> Option<PendingNavigation> {
    navigation_state.pending()
}

#[tauri::command]
fn acknowledge_navigation(
    navigation_state: tauri::State<'_, PendingNavigationState>,
    navigation_id: u64,
) -> bool {
    navigation_state.acknowledge(navigation_id)
}

#[tauri::command]
async fn refresh_global_hotkey(app: AppHandle) -> Result<DesktopHotkeyStatus, String> {
    run_blocking_desktop_command("refresh_global_hotkey", move || {
        refresh_global_hotkey_for_app(&app)
    })
    .await?
}

#[tauri::command]
async fn set_global_hotkey_capture_active(
    app: AppHandle,
    active: bool,
) -> Result<DesktopHotkeyStatus, String> {
    run_blocking_desktop_command("set_global_hotkey_capture_active", move || {
        set_global_hotkey_capture_active_blocking(&app, active)
    })
    .await?
}

fn set_global_hotkey_capture_active_blocking<R: Runtime>(
    app: &AppHandle<R>,
    active: bool,
) -> Result<DesktopHotkeyStatus, String> {
    let hotkey_state = app.state::<DesktopHotkeyState>();
    let _registration_guard = lock_unpoisoned(&hotkey_state.registration);
    if active {
        app.global_shortcut()
            .unregister_all()
            .map_err(|err| format!("Could not suspend global hotkey capture: {err}"))?;
        let message = "Global hotkey suspended while recording a new shortcut".to_string();
        write_shell_log(&message);
        hotkey_state.set_capture_suspended(true, message);
        return Ok(hotkey_state.status());
    }

    hotkey_state.set_capture_suspended(
        false,
        "Global hotkey capture finished; refreshing registration".to_string(),
    );
    refresh_global_hotkey_for_app_locked(app, &hotkey_state)
}

#[tauri::command]
fn initialize_desktop_window_frame(app: AppHandle) -> Result<(), String> {
    let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        return Err("main window not found".to_string());
    };
    apply_desktop_window_frame(&window)?;
    reveal_initial_main_window(&window)
}

#[tauri::command]
fn set_ui_locale(app: AppHandle, locale: String) -> Result<(), String> {
    let locale = UiLocale::parse(&locale)?;
    {
        let state = app.state::<UiLocaleState>();
        *lock_unpoisoned(&state.inner) = locale;
    }
    refresh_tray_visuals_for_app(&app, &tray_status_for_app(&app));
    Ok(())
}

fn reveal_initial_main_window<R: Runtime>(window: &WebviewWindow<R>) -> Result<(), String> {
    if INITIAL_MAIN_WINDOW_REVEALED.swap(true, Ordering::AcqRel) {
        return Ok(());
    }
    apply_desktop_window_icon_to_window(window, "initial reveal");
    window
        .show()
        .map_err(|err| format!("Could not reveal initialized main window: {err}"))?;
    write_shell_log("initial main window revealed after desktop frame initialization");
    Ok(())
}

fn schedule_initial_main_window_reveal_fallback(app: AppHandle) {
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(3));
        if INITIAL_MAIN_WINDOW_REVEALED.swap(true, Ordering::AcqRel) {
            return;
        }
        let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
            write_shell_log("initial main window reveal fallback could not find main window");
            return;
        };
        if let Err(err) = apply_desktop_window_frame(&window) {
            write_shell_log(&format!("initial main window frame fallback failed: {err}"));
        }
        apply_desktop_window_icon_to_window(&window, "initial reveal fallback");
        match window.show() {
            Ok(()) => write_shell_log("initial main window revealed by fallback"),
            Err(err) => write_shell_log(&format!(
                "initial main window reveal fallback failed: {err}"
            )),
        }
    });
}

#[tauri::command]
fn tray_status(app: AppHandle) -> TrayStatus {
    tray_status_for_app(&app)
}

#[tauri::command]
fn set_tray_update_status(
    app: AppHandle,
    status: TrayUpdateStatusInput,
) -> Result<TrayStatus, String> {
    let next = update_tray_status_for_app(&app, |state| {
        state.update_available = status.available;
        state.update_installing = status.installing
            || app
                .state::<desktop_update::DesktopUpdateInstallGate>()
                .is_active();
        state.update_version = status
            .version
            .map(|value| sanitize_update_field(&value, 32))
            .filter(|value| !value.is_empty());
        state.update_message = status
            .message
            .map(|value| sanitize_update_field(&value, 96))
            .unwrap_or_default();
    });
    Ok(next)
}

#[tauri::command]
fn set_tray_recording_state(
    app: AppHandle,
    active: bool,
    mode: Option<String>,
) -> Result<TrayStatus, String> {
    let next = update_tray_status_for_app(&app, |state| {
        state.recording_active = active;
        state.recording_mode = normalize_tray_recording_mode(mode.as_deref(), active);
    });
    Ok(next)
}

#[tauri::command]
async fn show_tray_panel(app: AppHandle) -> Result<(), String> {
    show_tray_panel_for_app(&app)
}

#[tauri::command]
fn hide_tray_panel(app: AppHandle) -> Result<(), String> {
    hide_tray_panel_for_app(&app)
}

#[tauri::command]
async fn tray_action(app: AppHandle, action: String) -> Result<(), String> {
    if action.starts_with("copy_transcript:") {
        // Backend HTTP and the OS clipboard can wait. Keep the WebView/UI
        // dispatcher responsive while resolving the selected durable ID.
        return tauri::async_runtime::spawn_blocking(move || handle_tray_action(&app, &action))
            .await
            .map_err(|_| "transcript_copy_failed".to_string())?;
    }
    if tray_action_blocks_on_backend(&action) {
        // Supervisor probes, backend restarts, and backend HTTP can block for
        // seconds; keep them off the async runtime's worker threads.
        return tauri::async_runtime::spawn_blocking(move || handle_tray_action(&app, &action))
            .await
            .map_err(|_| "tray_action_failed".to_string())?;
    }
    handle_tray_action(&app, &action)
}

fn tray_action_blocks_on_backend(action: &str) -> bool {
    matches!(
        action.trim(),
        "toggle_live" | "start_live" | "restart_backend"
    )
}

fn apply_desktop_window_frame<R: Runtime>(window: &tauri::WebviewWindow<R>) -> Result<(), String> {
    #[cfg(windows)]
    {
        apply_windows_desktop_window_frame(window)?;
    }
    #[cfg(not(windows))]
    {
        let _ = window;
    }
    Ok(())
}

#[cfg(windows)]
fn apply_windows_desktop_window_frame<R: Runtime>(
    window: &tauri::WebviewWindow<R>,
) -> Result<(), String> {
    let hwnd = window
        .hwnd()
        .map_err(|err| format!("failed to get main window handle: {err}"))?;

    unsafe {
        if let Err(err) = set_dwm_window_attribute(hwnd, DWMWA_BORDER_COLOR, &DWM_COLOR_NONE) {
            write_shell_log(&format!("desktop window border suppression skipped: {err}"));
        }
        if let Err(err) =
            set_dwm_window_attribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, &DWMWCP_ROUND)
        {
            write_shell_log(&format!("desktop window corner preference skipped: {err}"));
        }
    }

    write_shell_log("theme-invariant desktop window frame initialized");
    Ok(())
}

#[cfg(windows)]
unsafe fn set_dwm_window_attribute<T>(
    hwnd: windows::Win32::Foundation::HWND,
    attribute: windows::Win32::Graphics::Dwm::DWMWINDOWATTRIBUTE,
    value: &T,
) -> windows::core::Result<()> {
    unsafe {
        DwmSetWindowAttribute(
            hwnd,
            attribute,
            value as *const T as *const core::ffi::c_void,
            std::mem::size_of::<T>() as u32,
        )
    }
}

fn normalized_deep_link_metadata(value: &str, max_chars: usize) -> Option<String> {
    let normalized = value.trim();
    if normalized.is_empty()
        || normalized.chars().count() > max_chars
        || normalized.chars().any(char::is_control)
    {
        return None;
    }
    Some(normalized.to_string())
}

fn is_youtube_video_id(value: &str) -> bool {
    value.len() == 11
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
}

fn youtube_deep_link_request_is_valid(request: &YoutubeDeepLinkRequest) -> bool {
    is_youtube_video_id(&request.video_id)
        && request
            .title
            .as_deref()
            .is_none_or(|value| normalized_deep_link_metadata(value, 500).as_deref() == Some(value))
        && request
            .channel
            .as_deref()
            .is_none_or(|value| normalized_deep_link_metadata(value, 300).as_deref() == Some(value))
}

fn parse_youtube_deep_link(raw: &str) -> Option<YoutubeDeepLinkRequest> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > YOUTUBE_DEEP_LINK_MAX_BYTES {
        return None;
    }
    let parsed = Url::parse(raw).ok()?;
    if parsed.scheme() != YOUTUBE_DEEP_LINK_SCHEME
        || parsed.host_str() != Some(YOUTUBE_DEEP_LINK_HOST)
        || parsed.path() != YOUTUBE_DEEP_LINK_PATH
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.port().is_some()
        || parsed.fragment().is_some()
    {
        return None;
    }

    let mut version = None;
    let mut video_id = None;
    let mut title = None;
    let mut channel = None;
    for (key, value) in parsed.query_pairs() {
        let slot = match key.as_ref() {
            "v" => &mut version,
            "video" => &mut video_id,
            "title" => &mut title,
            "channel" => &mut channel,
            _ => return None,
        };
        if slot.replace(value.into_owned()).is_some() {
            return None;
        }
    }
    if version.as_deref() != Some(YOUTUBE_DEEP_LINK_VERSION) {
        return None;
    }
    let video_id = video_id.filter(|value| is_youtube_video_id(value))?;
    let title = match title {
        Some(value) => Some(normalized_deep_link_metadata(&value, 500)?),
        None => None,
    };
    let channel = match channel {
        Some(value) => Some(normalized_deep_link_metadata(&value, 300)?),
        None => None,
    };
    let request = YoutubeDeepLinkRequest {
        video_id,
        title,
        channel,
    };
    youtube_deep_link_request_is_valid(&request).then_some(request)
}

fn youtube_deep_link_request_from_args<I, S>(args: I) -> Option<YoutubeDeepLinkRequest>
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    args.into_iter()
        .skip(1)
        .find_map(|argument| parse_youtube_deep_link(argument.as_ref()))
}

fn youtube_import_navigation_path(request: &YoutubeDeepLinkRequest, request_id: &str) -> String {
    let mut query = form_urlencoded::Serializer::new(String::new());
    query.append_pair("browserVideo", &request.video_id);
    query.append_pair("browserRequest", request_id);
    if let Some(title) = request.title.as_deref() {
        query.append_pair("browserTitle", title);
    }
    if let Some(channel) = request.channel.as_deref() {
        query.append_pair("browserChannel", channel);
    }
    format!("/youtube?{}", query.finish())
}

#[cfg(windows)]
fn single_instance_deep_link_queue_dir(name: &str) -> PathBuf {
    let scope = redaction::hash_sensitive_identifier(name);
    env::temp_dir().join(format!("scriber-desktop-deep-links-{scope}"))
}

#[cfg(windows)]
fn enqueue_single_instance_deep_link(
    name: &str,
    request: &YoutubeDeepLinkRequest,
) -> Result<(), String> {
    if !youtube_deep_link_request_is_valid(request) {
        return Err("deep-link request failed validation".to_string());
    }
    let envelope = SingleInstanceDeepLinkEnvelope {
        created_at_ms: timestamp_millis(),
        request: request.clone(),
    };
    let payload = serde_json::to_vec(&envelope)
        .map_err(|error| format!("deep-link request serialization failed: {error}"))?;
    if payload.len() as u64 > SINGLE_INSTANCE_DEEP_LINK_MAX_BYTES {
        return Err("deep-link request exceeds the local handoff limit".to_string());
    }

    let queue_dir = single_instance_deep_link_queue_dir(name);
    fs::create_dir_all(&queue_dir)
        .map_err(|error| format!("deep-link handoff directory creation failed: {error}"))?;
    let request_id = Uuid::new_v4().simple().to_string();
    let temporary_path = queue_dir.join(format!(".{request_id}.tmp"));
    let request_path = queue_dir.join(format!("{request_id}.json"));
    let result = (|| -> Result<(), String> {
        let mut file = OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&temporary_path)
            .map_err(|error| format!("deep-link handoff creation failed: {error}"))?;
        file.write_all(&payload)
            .map_err(|error| format!("deep-link handoff write failed: {error}"))?;
        file.sync_all()
            .map_err(|error| format!("deep-link handoff flush failed: {error}"))?;
        fs::rename(&temporary_path, &request_path)
            .map_err(|error| format!("deep-link handoff commit failed: {error}"))?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temporary_path);
    }
    result
}

#[cfg(windows)]
fn drain_single_instance_deep_links(
    name: &str,
    not_before_ms: u128,
) -> Vec<YoutubeDeepLinkRequest> {
    let queue_dir = single_instance_deep_link_queue_dir(name);
    let mut paths = match fs::read_dir(&queue_dir) {
        Ok(entries) => entries
            .filter_map(Result::ok)
            .map(|entry| entry.path())
            .filter(|path| path.extension().and_then(|value| value.to_str()) == Some("json"))
            .collect::<Vec<_>>(),
        Err(_) => return Vec::new(),
    };
    paths.sort();
    let now_ms = timestamp_millis();
    let mut accepted = Vec::new();
    for path in paths.into_iter().take(64) {
        let envelope = (|| -> Option<SingleInstanceDeepLinkEnvelope> {
            let file = OpenOptions::new().read(true).open(&path).ok()?;
            if file.metadata().ok()?.len() > SINGLE_INSTANCE_DEEP_LINK_MAX_BYTES {
                return None;
            }
            let mut payload = Vec::new();
            file.take(SINGLE_INSTANCE_DEEP_LINK_MAX_BYTES + 1)
                .read_to_end(&mut payload)
                .ok()?;
            if payload.len() as u64 > SINGLE_INSTANCE_DEEP_LINK_MAX_BYTES {
                return None;
            }
            serde_json::from_slice(&payload).ok()
        })();
        let _ = fs::remove_file(&path);
        let Some(envelope) = envelope else {
            continue;
        };
        let current_enough = envelope.created_at_ms >= not_before_ms;
        let not_from_future = envelope.created_at_ms <= now_ms.saturating_add(5_000);
        let recent =
            now_ms.saturating_sub(envelope.created_at_ms) <= SINGLE_INSTANCE_DEEP_LINK_MAX_AGE_MS;
        if current_enough
            && not_from_future
            && recent
            && youtube_deep_link_request_is_valid(&envelope.request)
        {
            accepted.push((envelope.created_at_ms, envelope.request));
        }
    }
    accepted.sort_by_key(|(created_at_ms, _)| *created_at_ms);
    accepted.into_iter().map(|(_, request)| request).collect()
}

fn queue_youtube_deep_link_navigation<R: Runtime>(
    app: &AppHandle<R>,
    request: &YoutubeDeepLinkRequest,
    reveal_window: bool,
) -> Result<(), String> {
    if !youtube_deep_link_request_is_valid(request) {
        return Err("YouTube deep link failed validation".to_string());
    }
    let request_id = Uuid::new_v4().simple().to_string();
    let path = youtube_import_navigation_path(request, &request_id);
    let video_id_hash = redaction::hash_sensitive_identifier(&request.video_id);
    write_shell_log(&format!(
        "YouTube browser handoff accepted video_id_hash={video_id_hash}"
    ));
    if reveal_window {
        show_main_window_path(app, &path)
    } else {
        let navigation = app.state::<PendingNavigationState>().queue(&path);
        app.emit_to(MAIN_WINDOW_LABEL, TRAY_NAVIGATE_EVENT, navigation)
            .map_err(|error| format!("initial YouTube navigation event failed: {error}"))
    }
}

fn initialize_tls_crypto_provider() {
    // Reqwest's rustls-no-provider mode requires a process default before any
    // client is built, including Outlook refreshes on shell IPC worker threads.
    // Keep an existing provider if initialization has already happened.
    let _ = rustls::crypto::ring::default_provider().install_default();
}

pub fn run_with_context(context: tauri::Context<tauri::Wry>) {
    initialize_tls_crypto_provider();
    let initial_youtube_deep_link = youtube_deep_link_request_from_args(env::args());
    let single_instance_guard = match acquire_single_instance_guard_with_youtube_request(
        SINGLE_INSTANCE_MUTEX_NAME,
        initial_youtube_deep_link.as_ref(),
    ) {
        Ok(guard) => guard,
        Err(err) => {
            write_shell_log(&err);
            return;
        }
    };
    let cleaned_sidecars =
        audio_sidecar_client::cleanup_stray_audio_sidecar_processes("shellStartup");
    if cleaned_sidecars > 0 {
        write_shell_log(&format!(
            "cleaned {cleaned_sidecars} stray audio sidecar process(es) during shell startup"
        ));
    }
    let shell_ipc_config = shell_ipc::ShellIpcConfig::new();
    let shell_ipc_handle =
        match shell_ipc::start_shell_ipc_server(shell_ipc_config.clone(), |message| {
            write_shell_log(&message)
        }) {
            Ok(handle) => handle,
            Err(err) => {
                write_shell_log(&format!("shell IPC server unavailable: {err}"));
                None
            }
        };
    let backend_shell_ipc_config = if shell_ipc_handle.is_some() {
        Some(shell_ipc_config.clone())
    } else {
        None
    };
    let backend_manager = BackendManager::new(backend_shell_ipc_config);
    write_shell_log("early backend ensure deferred until Tauri setup completes");

    let app = tauri::Builder::default()
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, shortcut, event| {
                    handle_global_shortcut_event(app, shortcut, event.state);
                })
                .build(),
        )
        .on_menu_event(|app, event| {
            handle_shell_menu_event(app, event.id().as_ref());
        })
        .on_window_event(|window, event| {
            if window.label() == native_overlay::OVERLAY_WINDOW_LABEL {
                native_overlay::record_window_event(event);
            }
            if should_hide_window_instead_of_closing(window.label()) {
                if let tauri::WindowEvent::CloseRequested { .. } = event {
                    // Destroy the main WebView2 when closed to the tray so tray-idle
                    // holds zero Chromium renderer/GPU processes. `RunEvent::ExitRequested`
                    // keeps the shell process alive until explicit Quit, and `show_main_window`
                    // recreates the WebView lazily on demand.
                    write_shell_log(
                        "main window close requested; destroying WebView2 to tray (lazy recreate on show)",
                    );
                }
            }
        })
        .manage(single_instance_guard)
        .manage(BenchmarkHotkeyState::from_env())
        .manage(DesktopHotkeyState::new())
        .manage(PendingNavigationState::default())
        .manage(TrayState::default())
        .manage(desktop_update::DesktopUpdateInstallGate::default())
        .manage(UiLocaleState::default())
        .manage(NativeDeviceEventsState::new())
        .manage(ShellIpcState::new(shell_ipc_config, shell_ipc_handle))
        .manage(export_dialog::MeetingExportRegistry::default())
        .manage(backend_manager)
        .setup(move |app| {
            // WebViews may invoke commands even before setup finishes. Publish
            // both launch inputs atomically before any window is revealed;
            // earlier requests remain deferred by BackendManager's guards.
            app.state::<BackendManager>().configure_launch(
                app.package_info().version.to_string(),
                app.path().resource_dir().ok(),
            )?;
            configure_desktop_shell(app)?;
            schedule_initial_main_window_reveal_fallback(app.handle().clone());
            if let Some(request) = initial_youtube_deep_link.as_ref() {
                if let Err(error) = queue_youtube_deep_link_navigation(app.handle(), request, false)
                {
                    write_shell_log(&format!("initial YouTube browser handoff failed: {error}"));
                }
            }
            #[cfg(windows)]
            {
                let started_at_ms = app.state::<SingleInstanceGuard>().started_at_ms;
                for request in
                    drain_single_instance_deep_links(SINGLE_INSTANCE_MUTEX_NAME, started_at_ms)
                {
                    if let Err(error) =
                        queue_youtube_deep_link_navigation(app.handle(), &request, false)
                    {
                        write_shell_log(&format!(
                            "startup YouTube browser handoff failed: {error}"
                        ));
                    }
                }
            }
            start_single_instance_show_listener(app.handle().clone());
            native_overlay::set_app_handle(app.handle().clone());
            // Launch inputs and shell state are ready. Let Python start on the
            // supervisor thread while the hidden overlay and autostart finish.
            start_backend_supervisor(app.handle().clone());
            match native_overlay::create_overlay_window(app) {
                Ok(()) => write_shell_log("native overlay hidden window precreated"),
                Err(err) => write_shell_log(&format!(
                    "native overlay hidden window precreate skipped: {err}"
                )),
            }
            apply_desktop_autostart_preference(app.handle());
            write_shell_log(
                "setup backend ensure and global hotkey registration deferred to supervisor",
            );
            let native_events_handle =
                start_native_device_event_monitor_for_app(app.handle().clone());
            app.state::<NativeDeviceEventsState>()
                .set_handle(native_events_handle);
            start_shell_menu_smoke_actions(app.handle().clone());
            let shell_ipc_state = app.state::<ShellIpcState>();
            write_shell_log(&format!(
                "shell IPC state running={} pipe_hash={}",
                shell_ipc_state.is_running(),
                shell_ipc_state.config().pipe_name_hash()
            ));
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_backend_base_url,
            get_backend_access,
            capture_benchmark_button_marker,
            native_overlay_renderer_ready,
            backend_status,
            ensure_backend_running,
            restart_backend,
            get_desktop_autostart,
            set_desktop_autostart,
            global_hotkey_status,
            navigation_listener_ready,
            acknowledge_navigation,
            refresh_global_hotkey,
            set_global_hotkey_capture_active,
            initialize_desktop_window_frame,
            set_ui_locale,
            tray_status,
            set_tray_update_status,
            desktop_update::begin_desktop_update_install,
            desktop_update::finish_desktop_update_install,
            set_tray_recording_state,
            show_tray_panel,
            hide_tray_panel,
            tray_action,
            export_dialog::save_meeting_export,
            export_dialog::save_transcript_export,
            export_dialog::save_support_bundle,
            export_dialog::save_meeting_audio_export,
            export_dialog::open_meeting_export,
            export_dialog::reveal_meeting_export,
            export_dialog::copy_meeting_export_file
        ])
        .build(context)
        .expect("failed to build Scriber desktop shell");

    app.run(|_app_handle, event| match event {
        tauri::RunEvent::ExitRequested { api, .. } => {
            if !EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst) {
                api.prevent_exit();
                return;
            }
            _app_handle.state::<DesktopHotkeyState>().stop_remote();
            let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellExit");
            if stopped > 0 {
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) during shell exit"
                ));
            }
        }
        tauri::RunEvent::Exit => {
            _app_handle.state::<DesktopHotkeyState>().stop_remote();
            let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellExit");
            if stopped > 0 {
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) during shell exit"
                ));
            }
        }
        _ => {}
    });
}

fn configure_desktop_shell<R: Runtime>(app: &tauri::App<R>) -> tauri::Result<()> {
    apply_desktop_window_icon(app.handle());
    install_tray(app)?;
    Ok(())
}

fn should_hide_window_instead_of_closing(label: &str) -> bool {
    label == MAIN_WINDOW_LABEL
}

fn apply_desktop_autostart_preference<R: Runtime>(app: &AppHandle<R>) {
    if cfg!(debug_assertions) {
        write_shell_log("desktop autostart preference skipped in debug build");
        return;
    }

    let Some(choice_path) = desktop_autostart_user_choice_path(app) else {
        write_shell_log("desktop autostart preference skipped: app data directory unavailable");
        return;
    };

    match fs::read_to_string(&choice_path) {
        Ok(value) => {
            let Some(enabled) = parse_desktop_autostart_user_choice(&value) else {
                write_shell_log("desktop autostart preference ignored: invalid persisted value");
                return;
            };
            match set_desktop_autostart_enabled(enabled) {
                Ok(()) => {
                    let state = if enabled { "enabled" } else { "disabled" };
                    write_shell_log(&format!(
                        "desktop autostart reconciled from persisted preference: {state}"
                    ));
                }
                Err(err) => {
                    write_shell_log(&format!(
                        "desktop autostart preference reconciliation failed: {err}"
                    ));
                }
            }
            return;
        }
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
        Err(err) => {
            write_shell_log(&format!("desktop autostart preference read failed: {err}"));
            return;
        }
    }

    if !desktop_autostart_default_enabled() {
        write_shell_log("desktop autostart first-run default skipped by environment");
        return;
    }

    match set_desktop_autostart_enabled(true) {
        Ok(()) => {
            write_shell_log("desktop autostart enabled by install default");
        }
        Err(err) => {
            write_shell_log(&format!("desktop autostart install default skipped: {err}"));
        }
    }
}

fn parse_desktop_autostart_user_choice(value: &str) -> Option<bool> {
    match value.trim() {
        "enabled" => Some(true),
        "disabled" => Some(false),
        _ => None,
    }
}

fn desktop_autostart_default_enabled() -> bool {
    match env::var(AUTOSTART_DEFAULT_ENV) {
        Ok(value) => env_flag_enabled(&value),
        Err(_) => true,
    }
}

fn env_flag_enabled(value: &str) -> bool {
    !matches!(
        value.trim().to_ascii_lowercase().as_str(),
        "0" | "false" | "no" | "off" | "disabled"
    )
}

fn desktop_autostart_user_choice_path<R: Runtime>(app: &AppHandle<R>) -> Option<PathBuf> {
    app.path()
        .app_data_dir()
        .ok()
        .map(|dir| dir.join(AUTOSTART_USER_CHOICE_FILE))
}

fn persist_desktop_autostart_user_choice<R: Runtime>(app: &AppHandle<R>, enabled: bool) {
    let Some(path) = desktop_autostart_user_choice_path(app) else {
        write_shell_log(
            "desktop autostart user preference not persisted: app data directory unavailable",
        );
        return;
    };
    if let Some(parent) = path.parent() {
        if let Err(err) = fs::create_dir_all(parent) {
            write_shell_log(&format!(
                "desktop autostart user preference directory failed: {err}"
            ));
            return;
        }
    }
    let value: &[u8] = if enabled { b"enabled\n" } else { b"disabled\n" };
    if let Err(err) = fs::write(path, value) {
        write_shell_log(&format!(
            "desktop autostart user preference write failed: {err}"
        ));
    }
}

fn install_tray<R: Runtime>(app: &tauri::App<R>) -> tauri::Result<()> {
    let mut tray = TrayIconBuilder::with_id(TRAY_ID)
        .tooltip("Scriber")
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if should_show_tray_panel_for_event(&event) {
                request_tray_panel_from_event(tray.app_handle());
            }
        });

    tray = tray.icon(tray_icon_image(
        TrayIconKind::Normal,
        tray_scale_factor_for_app(app.handle()),
    ));

    tray.build(app)?;
    refresh_tray_menu_for_app(app.handle(), "startup");
    Ok(())
}

fn handle_shell_menu_event<R: Runtime>(app: &AppHandle<R>, item_id: &str) {
    if !is_shell_menu_item(item_id) {
        return;
    }

    if let Some(transcript_id) = item_id.strip_prefix(MENU_ITEM_COPY_TRANSCRIPT_PREFIX) {
        let app = app.clone();
        let transcript_id = transcript_id.to_string();
        tauri::async_runtime::spawn_blocking(move || {
            copy_recent_transcript_from_shell(&app, &transcript_id);
        });
        return;
    }

    match item_id {
        MENU_ITEM_SHOW_WINDOW => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                show_main_window(&app);
            });
        }
        MENU_ITEM_START_LIVE => {
            // Menu events run on the main UI thread; the supervisor check and
            // backend HTTP must not block it.
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                if let Err(err) = toggle_live_recording_from_shell(&app) {
                    write_shell_log(&format!("live recording tray action failed: {err}"));
                }
            });
        }
        MENU_ITEM_YOUTUBE => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let _ = show_main_window_path(&app, "/youtube");
            });
        }
        MENU_ITEM_FILE => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let _ = show_main_window_path(&app, "/file");
            });
        }
        MENU_ITEM_SETTINGS => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let _ = show_main_window_path(&app, "/settings");
            });
        }
        MENU_ITEM_INSTALL_UPDATE => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                let _ = show_main_window_path(&app, "/settings");
                if let Err(err) = app.emit(TRAY_STATUS_EVENT, tray_status_for_app(&app)) {
                    write_shell_log(&format!("tray update status emit failed: {err}"));
                }
            });
        }
        MENU_ITEM_RESTART_BACKEND => {
            // Backend termination can take up to the graceful+kill deadlines.
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || restart_backend_from_shell(&app));
        }
        MENU_ITEM_REFRESH_RECENT => {
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                refresh_tray_menu_for_app(&app, "manual refresh");
            });
        }
        MENU_ITEM_QUIT => {
            EXPLICIT_SHELL_EXIT_REQUESTED.store(true, Ordering::SeqCst);
            let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellQuit");
            if stopped > 0 {
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) before shell quit"
                ));
            }
            app.exit(0);
        }
        _ => {}
    }
}

fn ensure_or_create_main_window<R: Runtime>(app: &AppHandle<R>) -> Option<WebviewWindow<R>> {
    static CREATE_LOCK: Mutex<()> = Mutex::new(());
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        return Some(window);
    }
    let _guard = lock_unpoisoned(&CREATE_LOCK);
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        return Some(window);
    }
    match WebviewWindowBuilder::new(app, MAIN_WINDOW_LABEL, WebviewUrl::App("index.html".into()))
        .title("Scriber")
        .inner_size(1280.0, 860.0)
        .min_inner_size(960.0, 640.0)
        .resizable(true)
        .visible(false)
        .background_color(Color(0x20, 0x22, 0x25, 0xFF))
        .decorations(false)
        .shadow(false)
        .disable_drag_drop_handler()
        .additional_browser_args(MAIN_WINDOW_BROWSER_ARGS)
        .build()
    {
        Ok(window) => {
            write_shell_log("main window recreated lazily from tray");
            Some(window)
        }
        Err(err) => {
            write_shell_log(&format!("main window lazy recreate failed: {err}"));
            None
        }
    }
}

fn show_main_window<R: Runtime>(app: &AppHandle<R>) {
    let Some(window) = ensure_or_create_main_window(app) else {
        write_shell_log("main window focus requested, but the main window could not be created");
        return;
    };

    apply_desktop_window_icon_to_window(&window, "main window restore");
    if let Err(err) = ensure_main_window_visible(&window) {
        write_shell_log(&format!("main window visibility check failed: {err}"));
    }
    if let Err(err) = window.show() {
        write_shell_log(&format!("main window show failed: {err}"));
    }
    if let Err(err) = window.unminimize() {
        write_shell_log(&format!("main window unminimize failed: {err}"));
    }
    if let Err(err) = window.set_focus() {
        write_shell_log(&format!("main window focus failed: {err}"));
    }
}

fn ensure_main_window_visible<R: Runtime>(window: &WebviewWindow<R>) -> Result<(), String> {
    let monitors = window
        .available_monitors()
        .map_err(|err| format!("available monitor lookup failed: {err}"))?;
    if monitors.is_empty() {
        return Ok(());
    }

    let position = window
        .outer_position()
        .map_err(|err| format!("main window position lookup failed: {err}"))?;
    let size = window
        .outer_size()
        .map_err(|err| format!("main window size lookup failed: {err}"))?;

    let is_visible = monitors.iter().any(|monitor| {
        let work_area = monitor.work_area();
        physical_rect_has_min_visible_area(
            position.x,
            position.y,
            size.width,
            size.height,
            work_area.position.x,
            work_area.position.y,
            work_area.size.width,
            work_area.size.height,
            MIN_MAIN_WINDOW_VISIBLE_PX,
        )
    });
    if is_visible {
        return Ok(());
    }

    let target_monitor = window
        .current_monitor()
        .map_err(|err| format!("current monitor lookup failed: {err}"))?
        .or(window
            .primary_monitor()
            .map_err(|err| format!("primary monitor lookup failed: {err}"))?)
        .or_else(|| monitors.into_iter().next());

    let Some(monitor) = target_monitor else {
        return Ok(());
    };
    let work_area = monitor.work_area();
    let scale = monitor.scale_factor().max(0.25);
    let work_x = work_area.position.x as f64 / scale;
    let work_y = work_area.position.y as f64 / scale;
    let work_width = work_area.size.width as f64 / scale;
    let work_height = work_area.size.height as f64 / scale;
    let window_width = (size.width as f64 / scale).min(work_width);
    let window_height = (size.height as f64 / scale).min(work_height);
    let x = work_x + ((work_width - window_width) / 2.0).max(0.0);
    let y = work_y + ((work_height - window_height) / 2.0).max(0.0);

    window
        .set_position(LogicalPosition::new(x.round(), y.round()))
        .map_err(|err| format!("main window reposition failed: {err}"))?;
    write_shell_log("main window was off-screen and has been moved to a visible monitor");
    Ok(())
}

// Raw physical rectangles are intentionally passed without allocating wrapper
// structs because this helper also backs compact monitor-layout tests.
#[allow(clippy::too_many_arguments)]
fn physical_rect_has_min_visible_area(
    window_x: i32,
    window_y: i32,
    window_width: u32,
    window_height: u32,
    work_x: i32,
    work_y: i32,
    work_width: u32,
    work_height: u32,
    min_visible_px: i32,
) -> bool {
    if window_width == 0 || window_height == 0 || work_width == 0 || work_height == 0 {
        return false;
    }
    let minimum = i64::from(min_visible_px.max(1));
    let window_left = i64::from(window_x);
    let window_top = i64::from(window_y);
    let window_right = window_left + i64::from(window_width);
    let window_bottom = window_top + i64::from(window_height);
    let work_left = i64::from(work_x);
    let work_top = i64::from(work_y);
    let work_right = work_left + i64::from(work_width);
    let work_bottom = work_top + i64::from(work_height);
    let visible_width = (window_right.min(work_right) - window_left.max(work_left)).max(0);
    let visible_height = (window_bottom.min(work_bottom) - window_top.max(work_top)).max(0);
    visible_width >= minimum && visible_height >= minimum
}

fn start_shell_menu_smoke_actions<R>(app: AppHandle<R>)
where
    R: Runtime + 'static,
{
    let actions =
        parse_shell_menu_smoke_actions(&env::var(SHELL_MENU_SMOKE_ACTIONS_ENV).unwrap_or_default());
    if actions.is_empty() {
        return;
    }

    let trigger_path = env::var(SHELL_MENU_SMOKE_TRIGGER_FILE_ENV)
        .ok()
        .filter(|value| !value.trim().is_empty())
        .map(PathBuf::from);
    let trigger_timeout = env_duration_ms(
        SHELL_MENU_SMOKE_TRIGGER_TIMEOUT_MS_ENV,
        Duration::from_secs(60),
        Duration::from_secs(1),
        Duration::from_secs(300),
    );
    let action_delay = env_duration_ms(
        SHELL_MENU_SMOKE_ACTION_DELAY_MS_ENV,
        Duration::from_millis(250),
        Duration::from_millis(0),
        Duration::from_secs(30),
    );
    let quit_barrier_path = env::var(SHELL_MENU_SMOKE_QUIT_BARRIER_FILE_ENV)
        .ok()
        .filter(|value| !value.trim().is_empty())
        .map(PathBuf::from);
    let quit_barrier_timeout = env_duration_ms(
        SHELL_MENU_SMOKE_QUIT_BARRIER_TIMEOUT_MS_ENV,
        Duration::from_secs(10),
        Duration::from_millis(250),
        Duration::from_secs(60),
    );

    if let Err(err) = std::thread::Builder::new()
        .name("shell-menu-smoke".to_string())
        .spawn(move || {
            if let Some(path) = trigger_path.as_ref() {
                write_shell_log(&format!(
                    "shell menu smoke waiting for trigger path_hash={}",
                    redaction::hash_sensitive_identifier(&path.display().to_string())
                ));
                if !wait_for_shell_menu_smoke_trigger(path, trigger_timeout) {
                    write_shell_log("shell menu smoke trigger timed out");
                    return;
                }
                write_shell_log("shell menu smoke trigger observed");
            }

            for action in actions {
                if !action_delay.is_zero() {
                    std::thread::sleep(action_delay);
                }
                match action {
                    ShellMenuSmokeAction::ShowWindow => run_shell_menu_smoke_show_window(&app),
                    ShellMenuSmokeAction::CopyRecent => run_shell_menu_smoke_copy_recent(&app),
                    ShellMenuSmokeAction::HotkeyPress => run_shell_menu_smoke_hotkey_event(
                        &app,
                        ShortcutState::Pressed,
                        "hotkey-press",
                    ),
                    ShellMenuSmokeAction::HotkeyRelease => run_shell_menu_smoke_hotkey_event(
                        &app,
                        ShortcutState::Released,
                        "hotkey-release",
                    ),
                    ShellMenuSmokeAction::OverlayInitializing => {
                        run_shell_menu_smoke_overlay_show("initializing")
                    }
                    ShellMenuSmokeAction::OverlayRecording => {
                        run_shell_menu_smoke_overlay_show("recording")
                    }
                    ShellMenuSmokeAction::OverlayTranscribing => {
                        run_shell_menu_smoke_overlay_show("transcribing")
                    }
                    ShellMenuSmokeAction::OverlayHide => run_shell_menu_smoke_overlay_hide(),
                    ShellMenuSmokeAction::Quit => {
                        if let Some(path) = quit_barrier_path.as_ref() {
                            write_shell_log(&format!(
                                "shell menu smoke waiting for frontend performance barrier path_hash={}",
                                redaction::hash_sensitive_identifier(&path.display().to_string())
                            ));
                            if wait_for_shell_menu_smoke_trigger(path, quit_barrier_timeout) {
                                write_shell_log(
                                    "shell menu smoke frontend performance barrier observed",
                                );
                            } else {
                                write_shell_log(
                                    "shell menu smoke frontend performance barrier timed out",
                                );
                            }
                        }
                        run_shell_menu_smoke_quit(&app);
                        break;
                    }
                }
            }
        })
    {
        write_shell_log(&format!("shell menu smoke thread failed: {err}"));
    }
}

fn parse_shell_menu_smoke_actions(raw: &str) -> Vec<ShellMenuSmokeAction> {
    raw.split([',', ';', ' ', '\n', '\r', '\t'])
        .filter_map(|part| match part.trim().to_ascii_lowercase().as_str() {
            "show" | "open" | "open-window" | "show-window" => {
                Some(ShellMenuSmokeAction::ShowWindow)
            }
            "copy-recent" | "copy-recent-transcript" | "recent-copy" => {
                Some(ShellMenuSmokeAction::CopyRecent)
            }
            "hotkey-press" | "push-to-talk-press" | "ptt-press" => {
                Some(ShellMenuSmokeAction::HotkeyPress)
            }
            "hotkey-release" | "push-to-talk-release" | "ptt-release" => {
                Some(ShellMenuSmokeAction::HotkeyRelease)
            }
            "overlay-initializing" | "overlay-preparing" => {
                Some(ShellMenuSmokeAction::OverlayInitializing)
            }
            "overlay-recording" => Some(ShellMenuSmokeAction::OverlayRecording),
            "overlay-transcribing" | "overlay-finalizing" => {
                Some(ShellMenuSmokeAction::OverlayTranscribing)
            }
            "overlay-hide" | "hide-overlay" => Some(ShellMenuSmokeAction::OverlayHide),
            "quit" | "exit" => Some(ShellMenuSmokeAction::Quit),
            _ => None,
        })
        .collect()
}

fn wait_for_shell_menu_smoke_trigger(path: &Path, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if path.exists() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    path.exists()
}

fn run_shell_menu_smoke_show_window<R: Runtime>(app: &AppHandle<R>) {
    let started = Instant::now();
    let mut hide_succeeded = false;
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        match window.hide() {
            Ok(()) => {
                hide_succeeded = true;
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(err) => write_shell_log(&format!("shell menu smoke setup hide failed: {err}")),
        }
    } else {
        write_shell_log("shell menu smoke setup hide skipped: main window not found");
    }

    show_main_window(app);
    std::thread::sleep(Duration::from_millis(100));
    let visible = app
        .get_webview_window(MAIN_WINDOW_LABEL)
        .and_then(|window| window.is_visible().ok())
        .unwrap_or(false);
    write_shell_log(&format!(
        "shell menu smoke action show-window completed elapsedMs={} visible={} hideSucceeded={}",
        started.elapsed().as_millis(),
        visible,
        hide_succeeded
    ));
}

fn run_shell_menu_smoke_copy_recent<R: Runtime>(app: &AppHandle<R>) {
    let started = Instant::now();
    let manager = app.state::<BackendManager>();
    let status = manager.ensure_started();
    if !status.ready {
        write_shell_log(&format!(
            "shell menu smoke action copy-recent skipped ready=false message={}",
            status.message
        ));
        return;
    }
    match fetch_recent_transcript_ids(&manager.access()) {
        Ok(ids) => {
            let Some(transcript_id) = ids.first() else {
                write_shell_log(&format!(
                    "shell menu smoke action copy-recent completed elapsedMs={} copied=false reason=empty",
                    started.elapsed().as_millis()
                ));
                return;
            };
            let copied = copy_recent_transcript_from_shell(app, transcript_id);
            write_shell_log(&format!(
                "shell menu smoke action copy-recent completed elapsedMs={} copied={} transcriptId={}",
                started.elapsed().as_millis(),
                copied,
                transcript_id
            ));
        }
        Err(err) => write_shell_log(&format!(
            "shell menu smoke action copy-recent failed elapsedMs={} error={err}",
            started.elapsed().as_millis()
        )),
    }
}

fn run_shell_menu_smoke_hotkey_event<R: Runtime>(
    app: &AppHandle<R>,
    event_state: ShortcutState,
    label: &str,
) {
    let started = Instant::now();
    let status = match refresh_global_hotkey_for_app(app) {
        Ok(status) => status,
        Err(err) => {
            write_shell_log(&format!(
                "shell menu smoke action {label} completed elapsedMs={} mode=unknown path=none dispatched=false posted=false error=refresh_failed:{}",
                started.elapsed().as_millis(),
                sanitize_shell_log_token(&err)
            ));
            return;
        }
    };
    let action = app.try_state::<DesktopHotkeyState>().and_then(|state| {
        shortcut_id_for_hotkey(&status.hotkey).and_then(|shortcut_id| {
            state.action_for_event(shortcut_id, event_state, Instant::now())
        })
    });
    let Some(action) = action else {
        write_shell_log(&format!(
            "shell menu smoke action {label} completed elapsedMs={} mode={} path=none dispatched=false posted=false",
            started.elapsed().as_millis(),
            status.mode
        ));
        return;
    };

    let path = action.path;
    let manager = app.state::<BackendManager>();
    let backend_status = manager.ensure_started();
    let (posted, error) = if backend_status.ready {
        match post_backend_path_with_body(
            &manager.access(),
            path,
            action.request_body(None).as_ref(),
        ) {
            Ok(_) => (true, String::new()),
            Err(err) => (false, sanitize_shell_log_token(&err)),
        }
    } else {
        (
            false,
            sanitize_shell_log_token(&format!("backend_not_ready:{}", backend_status.message)),
        )
    };
    write_shell_log(&format!(
        "shell menu smoke action {label} completed elapsedMs={} mode={} path={} dispatched=true posted={} error={}",
        started.elapsed().as_millis(),
        status.mode,
        path,
        posted,
        error
    ));
}

fn run_shell_menu_smoke_overlay_show(mode: &str) {
    let started = Instant::now();
    match native_overlay::handle_shell_command_on_ui_thread("overlayShow", &json!({ "mode": mode }))
    {
        Ok(status) => {
            let visible = status
                .get("visible")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let reported_mode = status
                .get("mode")
                .and_then(Value::as_str)
                .unwrap_or("unknown");
            let available = status
                .get("available")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            write_shell_log(&format!(
                "shell menu smoke action overlay-{mode} completed elapsedMs={} mode={} visible={} available={}",
                started.elapsed().as_millis(),
                sanitize_shell_log_token(reported_mode),
                visible,
                available
            ));
        }
        Err(err) => write_shell_log(&format!(
            "shell menu smoke action overlay-{mode} failed elapsedMs={} error={}",
            started.elapsed().as_millis(),
            sanitize_shell_log_token(&err)
        )),
    }
}

fn run_shell_menu_smoke_overlay_hide() {
    let started = Instant::now();
    match native_overlay::handle_shell_command_on_ui_thread("overlayHide", &json!({})) {
        Ok(status) => {
            let visible = status
                .get("visible")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let mode = status
                .get("mode")
                .and_then(Value::as_str)
                .unwrap_or("unknown");
            let available = status
                .get("available")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            write_shell_log(&format!(
                "shell menu smoke action overlay-hide completed elapsedMs={} mode={} visible={} available={}",
                started.elapsed().as_millis(),
                sanitize_shell_log_token(mode),
                visible,
                available
            ));
        }
        Err(err) => write_shell_log(&format!(
            "shell menu smoke action overlay-hide failed elapsedMs={} error={}",
            started.elapsed().as_millis(),
            sanitize_shell_log_token(&err)
        )),
    }
}

fn run_shell_menu_smoke_quit<R: Runtime>(app: &AppHandle<R>) {
    let started = Instant::now();
    EXPLICIT_SHELL_EXIT_REQUESTED.store(true, Ordering::SeqCst);
    let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellMenuSmokeQuit");
    write_shell_log(&format!(
        "shell menu smoke action quit completed elapsedMs={} stoppedSidecars={} exitRequested=true",
        started.elapsed().as_millis(),
        stopped
    ));
    app.exit(0);
}

fn restart_backend_from_shell<R: Runtime>(app: &AppHandle<R>) {
    let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("backendRestartMenu");
    if stopped > 0 {
        write_shell_log(&format!(
            "stopped {stopped} audio sidecar(s) before backend restart menu action"
        ));
    }
    let manager = app.state::<BackendManager>();
    match manager.restart() {
        Ok(status) => {
            let pid_hash = status
                .pid
                .map(diagnostic_process_id_hash)
                .unwrap_or_else(|| "none".to_string());
            write_shell_log(&format!(
                "backend restart requested from shell menu; pid_hash={} ready={} launch_kind={}",
                pid_hash, status.ready, status.launch_kind
            ));
        }
        Err(err) => write_shell_log(&format!("backend restart from shell menu failed: {err}")),
    }
    refresh_tray_menu_for_app(app, "backend restart");
}

fn is_shell_menu_item(item_id: &str) -> bool {
    matches!(
        item_id,
        MENU_ITEM_SHOW_WINDOW
            | MENU_ITEM_START_LIVE
            | MENU_ITEM_YOUTUBE
            | MENU_ITEM_FILE
            | MENU_ITEM_SETTINGS
            | MENU_ITEM_INSTALL_UPDATE
            | MENU_ITEM_RESTART_BACKEND
            | MENU_ITEM_REFRESH_RECENT
            | MENU_ITEM_QUIT
    ) || item_id.starts_with(MENU_ITEM_COPY_TRANSCRIPT_PREFIX)
}

fn build_native_tray_menu<R: Runtime>(
    app: &AppHandle<R>,
    recent: &[(String, String)],
) -> tauri::Result<Menu<R>> {
    let locale = ui_locale_for_app(app);
    let status = tray_status_for_app(app);
    let is_de = locale == UiLocale::De;

    let open_label = if is_de {
        "Scriber öffnen"
    } else {
        "Open Scriber"
    };
    let live_label = if status.recording_active {
        if is_de {
            "Diktat stoppen"
        } else {
            "Stop dictation"
        }
    } else if is_de {
        "Diktat starten"
    } else {
        "Start dictation"
    };
    let recent_label = if is_de {
        "Letzte Transkripte kopieren"
    } else {
        "Copy recent transcripts"
    };
    let refresh_label = if is_de { "Aktualisieren" } else { "Refresh" };
    let empty_recent_label = if is_de {
        "Keine aktuellen Transkripte"
    } else {
        "No recent transcripts"
    };
    let file_label = if is_de {
        "Datei transkribieren"
    } else {
        "Transcribe file"
    };
    let settings_label = if is_de { "Einstellungen" } else { "Settings" };
    let update_label = if is_de {
        "Update installieren"
    } else {
        "Install update"
    };
    let restart_label = if is_de {
        "Backend neu starten"
    } else {
        "Restart backend"
    };
    let quit_label = if is_de { "Beenden" } else { "Quit" };

    let menu = Menu::new(app)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_SHOW_WINDOW,
        open_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_START_LIVE,
        live_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;

    let recent_submenu = Submenu::new(app, recent_label, true)?;
    if recent.is_empty() {
        recent_submenu.append(&MenuItem::with_id(
            app,
            "scriber-recent-empty",
            empty_recent_label,
            false,
            None::<&str>,
        )?)?;
    } else {
        for (id, label) in recent {
            let item_id = format!("{MENU_ITEM_COPY_TRANSCRIPT_PREFIX}{id}");
            recent_submenu.append(&MenuItem::with_id(app, item_id, label, true, None::<&str>)?)?;
        }
    }
    recent_submenu.append(&PredefinedMenuItem::separator(app)?)?;
    recent_submenu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_REFRESH_RECENT,
        refresh_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&recent_submenu)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;

    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_YOUTUBE,
        "YouTube",
        true,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_FILE,
        file_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_SETTINGS,
        settings_label,
        true,
        None::<&str>,
    )?)?;
    if status.update_available {
        menu.append(&MenuItem::with_id(
            app,
            MENU_ITEM_INSTALL_UPDATE,
            update_label,
            true,
            None::<&str>,
        )?)?;
    }
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_RESTART_BACKEND,
        restart_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_QUIT,
        quit_label,
        true,
        None::<&str>,
    )?)?;
    Ok(menu)
}

fn fetch_recent_transcript_menu_entries(access: &BackendAccess) -> Vec<(String, String)> {
    let Ok(value) = request_backend_json(access, "GET", "/api/transcripts/recent") else {
        return Vec::new();
    };
    let Some(items) = value.get("items").and_then(Value::as_array) else {
        return Vec::new();
    };
    let mut entries = Vec::new();
    for item in items {
        let status = value_string(item, "status");
        if !status.eq_ignore_ascii_case("completed") {
            continue;
        }
        let id = value_string(item, "id");
        if !is_safe_transcript_id(&id) {
            continue;
        }
        let preview = value_string(item, "preview");
        let title = value_string(item, "title");
        let raw_label = if !preview.trim().is_empty() {
            preview
        } else if !title.trim().is_empty() {
            title
        } else {
            id.clone()
        };
        entries.push((id, truncate_menu_label(&raw_label, 52)));
        if entries.len() >= TRAY_RECENT_TRANSCRIPT_LIMIT {
            break;
        }
    }
    entries
}

fn truncate_menu_label(text: &str, max_chars: usize) -> String {
    let collapsed = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() <= max_chars {
        return collapsed;
    }
    let mut out = collapsed
        .chars()
        .take(max_chars.saturating_sub(3))
        .collect::<String>();
    out.push_str("...");
    out
}

fn refresh_tray_menu_for_app<R: Runtime>(app: &AppHandle<R>, reason: &str) {
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        write_shell_log(&format!(
            "tray menu refresh skipped ({reason}): tray not found"
        ));
        return;
    };
    let recent = if matches!(reason, "backend ready" | "manual refresh") {
        app.try_state::<BackendManager>()
            .map(|manager| fetch_recent_transcript_menu_entries(&manager.access()))
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    match build_native_tray_menu(app, &recent) {
        Ok(menu) => {
            if let Err(err) = tray.set_menu(Some(menu)) {
                write_shell_log(&format!("tray native menu update failed ({reason}): {err}"));
            }
        }
        Err(err) => {
            write_shell_log(&format!("tray native menu build failed ({reason}): {err}"));
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TrayIconKind {
    Normal,
    Update,
    Recording,
}

const TRAY_ICON_SIZES: [u32; 8] = [16, 20, 24, 28, 32, 36, 40, 48];

fn tray_icon_size_for_scale_factor(scale_factor: f64) -> u32 {
    let scale_factor = if scale_factor.is_finite() {
        scale_factor.clamp(1.0, 3.0)
    } else {
        1.0
    };
    let target = (16.0 * scale_factor).round() as u32;
    *TRAY_ICON_SIZES
        .iter()
        .min_by_key(|size| size.abs_diff(target))
        .expect("tray icon sizes must not be empty")
}

fn tray_icon_bytes(kind: TrayIconKind, size: u32) -> &'static [u8] {
    match (kind, size) {
        (TrayIconKind::Normal, 16) => include_bytes!("../icons/tray-normal-16.rgba"),
        (TrayIconKind::Normal, 20) => include_bytes!("../icons/tray-normal-20.rgba"),
        (TrayIconKind::Normal, 24) => include_bytes!("../icons/tray-normal-24.rgba"),
        (TrayIconKind::Normal, 28) => include_bytes!("../icons/tray-normal-28.rgba"),
        (TrayIconKind::Normal, 32) => include_bytes!("../icons/tray-normal-32.rgba"),
        (TrayIconKind::Normal, 36) => include_bytes!("../icons/tray-normal-36.rgba"),
        (TrayIconKind::Normal, 40) => include_bytes!("../icons/tray-normal-40.rgba"),
        (TrayIconKind::Normal, 48) => include_bytes!("../icons/tray-normal-48.rgba"),
        (TrayIconKind::Update, 16) => include_bytes!("../icons/tray-update-16.rgba"),
        (TrayIconKind::Update, 20) => include_bytes!("../icons/tray-update-20.rgba"),
        (TrayIconKind::Update, 24) => include_bytes!("../icons/tray-update-24.rgba"),
        (TrayIconKind::Update, 28) => include_bytes!("../icons/tray-update-28.rgba"),
        (TrayIconKind::Update, 32) => include_bytes!("../icons/tray-update-32.rgba"),
        (TrayIconKind::Update, 36) => include_bytes!("../icons/tray-update-36.rgba"),
        (TrayIconKind::Update, 40) => include_bytes!("../icons/tray-update-40.rgba"),
        (TrayIconKind::Update, 48) => include_bytes!("../icons/tray-update-48.rgba"),
        (TrayIconKind::Recording, 16) => include_bytes!("../icons/tray-recording-16.rgba"),
        (TrayIconKind::Recording, 20) => include_bytes!("../icons/tray-recording-20.rgba"),
        (TrayIconKind::Recording, 24) => include_bytes!("../icons/tray-recording-24.rgba"),
        (TrayIconKind::Recording, 28) => include_bytes!("../icons/tray-recording-28.rgba"),
        (TrayIconKind::Recording, 32) => include_bytes!("../icons/tray-recording-32.rgba"),
        (TrayIconKind::Recording, 36) => include_bytes!("../icons/tray-recording-36.rgba"),
        (TrayIconKind::Recording, 40) => include_bytes!("../icons/tray-recording-40.rgba"),
        (TrayIconKind::Recording, 48) => include_bytes!("../icons/tray-recording-48.rgba"),
        _ => unreachable!("unsupported tray icon size {size}"),
    }
}

fn tray_icon_image(kind: TrayIconKind, scale_factor: f64) -> Image<'static> {
    let size = tray_icon_size_for_scale_factor(scale_factor);
    Image::new(tray_icon_bytes(kind, size), size, size)
}

fn tray_scale_factor_for_app<R: Runtime>(app: &AppHandle<R>) -> f64 {
    app.primary_monitor()
        .ok()
        .flatten()
        .map(|monitor| monitor.scale_factor())
        .unwrap_or(1.0)
}

fn desktop_window_icon_image() -> Image<'static> {
    Image::new(include_bytes!("../icons/window-icon.rgba"), 256, 256)
}

#[cfg(windows)]
const WINDOWS_ICON_RESOURCE_VERSION: u32 = 0x0003_0000;
#[cfg(windows)]
const WINDOWS_TASKBAR_ICON_SIZE: u16 = 256;
#[cfg(windows)]
const WINDOWS_TITLEBAR_ICON_SIZE: u16 = 32;

#[cfg(windows)]
#[derive(Debug)]
struct OwnedWindowsIcon {
    // Store the opaque handle value rather than the pointer alias so the
    // process-lifetime icon set can safely live in a Sync OnceLock. Windows
    // HICON handles are immutable after creation and may be sent in a message
    // to the window thread.
    handle: usize,
}

#[cfg(windows)]
impl OwnedWindowsIcon {
    fn from_ico_resource_bits(bits: &[u8], requested_size: u16) -> Result<Self, String> {
        let resource_size = u32::try_from(bits.len())
            .map_err(|_| "Windows icon resource is too large".to_string())?;
        let handle = unsafe {
            CreateIconFromResourceEx(
                bits.as_ptr(),
                resource_size,
                1,
                WINDOWS_ICON_RESOURCE_VERSION,
                i32::from(requested_size),
                i32::from(requested_size),
                LR_DEFAULTCOLOR,
            )
        };
        if handle.is_null() {
            return Err(format!(
                "CreateIconFromResourceEx failed for {requested_size}px icon (Win32 error {})",
                unsafe { GetLastError() }
            ));
        }
        Ok(Self {
            handle: handle as usize,
        })
    }

    fn raw(&self) -> HICON {
        self.handle as HICON
    }
}

#[cfg(windows)]
impl Drop for OwnedWindowsIcon {
    fn drop(&mut self) {
        if self.handle != 0 {
            unsafe {
                DestroyIcon(self.raw());
            }
        }
    }
}

#[cfg(windows)]
#[derive(Debug)]
struct NativeWindowsWindowIcons {
    big: OwnedWindowsIcon,
    small: OwnedWindowsIcon,
}

#[cfg(windows)]
static NATIVE_WINDOWS_WINDOW_ICONS: OnceLock<Result<NativeWindowsWindowIcons, String>> =
    OnceLock::new();

#[cfg(windows)]
fn ico_resource_bits_for_size(ico: &[u8], requested_size: u16) -> Result<&[u8], String> {
    const ICO_HEADER_BYTES: usize = 6;
    const ICO_DIRECTORY_ENTRY_BYTES: usize = 16;

    if ico.len() < ICO_HEADER_BYTES {
        return Err("Windows icon resource has a truncated header".to_string());
    }
    let reserved = u16::from_le_bytes([ico[0], ico[1]]);
    let resource_type = u16::from_le_bytes([ico[2], ico[3]]);
    let entry_count = usize::from(u16::from_le_bytes([ico[4], ico[5]]));
    if reserved != 0 || resource_type != 1 || entry_count == 0 {
        return Err("Windows icon resource has an invalid ICO directory".to_string());
    }
    let directory_bytes = entry_count
        .checked_mul(ICO_DIRECTORY_ENTRY_BYTES)
        .and_then(|bytes| ICO_HEADER_BYTES.checked_add(bytes))
        .ok_or_else(|| "Windows icon resource directory overflowed".to_string())?;
    if ico.len() < directory_bytes {
        return Err("Windows icon resource has a truncated directory".to_string());
    }

    for index in 0..entry_count {
        let entry = ICO_HEADER_BYTES + index * ICO_DIRECTORY_ENTRY_BYTES;
        let width = if ico[entry] == 0 {
            256
        } else {
            u16::from(ico[entry])
        };
        let height = if ico[entry + 1] == 0 {
            256
        } else {
            u16::from(ico[entry + 1])
        };
        if width != requested_size || height != requested_size {
            continue;
        }

        let resource_size = u32::from_le_bytes([
            ico[entry + 8],
            ico[entry + 9],
            ico[entry + 10],
            ico[entry + 11],
        ]) as usize;
        let resource_offset = u32::from_le_bytes([
            ico[entry + 12],
            ico[entry + 13],
            ico[entry + 14],
            ico[entry + 15],
        ]) as usize;
        let resource_end = resource_offset
            .checked_add(resource_size)
            .ok_or_else(|| "Windows icon image range overflowed".to_string())?;
        if resource_offset < directory_bytes || resource_end > ico.len() || resource_size == 0 {
            return Err(format!(
                "Windows {requested_size}px icon image points outside the ICO resource"
            ));
        }
        return Ok(&ico[resource_offset..resource_end]);
    }

    Err(format!(
        "Windows icon resource does not contain a native {requested_size}px frame"
    ))
}

#[cfg(windows)]
fn load_native_windows_window_icons() -> Result<NativeWindowsWindowIcons, String> {
    let ico = include_bytes!("../icons/icon.ico");
    let big_bits = ico_resource_bits_for_size(ico, WINDOWS_TASKBAR_ICON_SIZE)?;
    let small_bits = ico_resource_bits_for_size(ico, WINDOWS_TITLEBAR_ICON_SIZE)?;
    let big = OwnedWindowsIcon::from_ico_resource_bits(big_bits, WINDOWS_TASKBAR_ICON_SIZE)?;
    let small = OwnedWindowsIcon::from_ico_resource_bits(small_bits, WINDOWS_TITLEBAR_ICON_SIZE)?;
    Ok(NativeWindowsWindowIcons { big, small })
}

#[cfg(windows)]
fn native_windows_window_icons() -> Result<&'static NativeWindowsWindowIcons, String> {
    match NATIVE_WINDOWS_WINDOW_ICONS.get_or_init(load_native_windows_window_icons) {
        Ok(icons) => Ok(icons),
        Err(err) => Err(err.clone()),
    }
}

#[cfg(windows)]
fn apply_native_windows_window_icons<R: Runtime>(window: &WebviewWindow<R>) -> Result<(), String> {
    let hwnd = window
        .hwnd()
        .map_err(|err| format!("failed to get main window handle: {err}"))?;
    let icons = native_windows_window_icons()?;

    // Tauri's WebviewWindow::set_icon currently reaches Tao's Small icon path
    // only. The Windows shell may ask WM_GETICON(ICON_BIG) for the live taskbar
    // button and otherwise fall back to the PE/class icon, which can leave a
    // stale icon visible until Windows refreshes its shell cache. Set both
    // per-window handles explicitly so the live HWND is authoritative.
    unsafe {
        SendMessageW(
            hwnd.0,
            WM_SETICON,
            ICON_BIG as usize,
            icons.big.raw() as isize,
        );
        SendMessageW(
            hwnd.0,
            WM_SETICON,
            ICON_SMALL as usize,
            icons.small.raw() as isize,
        );

        let observed_big = SendMessageW(hwnd.0, WM_GETICON, ICON_BIG as usize, 0);
        let observed_small = SendMessageW(hwnd.0, WM_GETICON, ICON_SMALL as usize, 0);
        if observed_big != icons.big.raw() as isize || observed_small != icons.small.raw() as isize
        {
            return Err(
                "Windows did not retain the explicit big and small window icons".to_string(),
            );
        }
    }

    Ok(())
}

fn apply_desktop_window_icon<R: Runtime>(app: &AppHandle<R>) {
    let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        write_shell_log("desktop window icon skipped: main window not found");
        return;
    };
    apply_desktop_window_icon_to_window(&window, "desktop setup");
}

fn apply_desktop_window_icon_to_window<R: Runtime>(window: &WebviewWindow<R>, reason: &str) {
    if let Err(err) = window.set_icon(desktop_window_icon_image()) {
        write_shell_log(&format!(
            "desktop window icon update failed ({reason}): {err}"
        ));
    }
    #[cfg(windows)]
    if let Err(err) = apply_native_windows_window_icons(window) {
        write_shell_log(&format!(
            "native Windows taskbar icon update failed ({reason}): {err}"
        ));
    }
}

fn tray_icon_kind(status: &TrayStatus) -> TrayIconKind {
    if status.recording_active {
        return TrayIconKind::Recording;
    }
    if status.update_available || status.update_installing {
        return TrayIconKind::Update;
    }
    TrayIconKind::Normal
}

fn tray_tooltip(status: &TrayStatus, locale: UiLocale) -> String {
    if status.recording_active {
        return match locale {
            UiLocale::De => "Scriber nimmt auf".to_string(),
            UiLocale::En => "Scriber is recording".to_string(),
        };
    }
    if status.update_installing {
        return match locale {
            UiLocale::De => "Scriber installiert ein Update".to_string(),
            UiLocale::En => "Scriber is installing an update".to_string(),
        };
    }
    if status.update_available {
        if let Some(version) = status.update_version.as_deref() {
            if !version.trim().is_empty() {
                return match locale {
                    UiLocale::De => format!("Scriber {version} kann installiert werden"),
                    UiLocale::En => format!("Scriber {version} is ready to install"),
                };
            }
        }
        return match locale {
            UiLocale::De => "Das Scriber-Update kann installiert werden".to_string(),
            UiLocale::En => "Scriber update is ready to install".to_string(),
        };
    }
    "Scriber".to_string()
}

pub(crate) fn ui_locale_for_app<R: Runtime>(app: &AppHandle<R>) -> UiLocale {
    let Some(state) = app.try_state::<UiLocaleState>() else {
        return UiLocale::En;
    };
    let locale = *lock_unpoisoned(&state.inner);
    locale
}

fn tray_status_for_app<R: Runtime>(app: &AppHandle<R>) -> TrayStatus {
    let Some(state) = app.try_state::<TrayState>() else {
        return TrayStatus::from(&TrayStatusInner::default());
    };
    let state = state
        .inner
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    TrayStatus::from(&*state)
}

fn update_tray_status_for_app<R: Runtime>(
    app: &AppHandle<R>,
    update: impl FnOnce(&mut TrayStatusInner),
) -> TrayStatus {
    let (status, changed) = app.state::<TrayState>().update(update);
    if changed {
        refresh_tray_visuals_for_app(app, &status);
        refresh_tray_menu_for_app(app, "tray status");
        emit_tray_status_for_app(app, &status);
    }
    status
}

fn refresh_tray_visuals_for_app<R: Runtime>(app: &AppHandle<R>, status: &TrayStatus) {
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        return;
    };
    if let Err(err) = tray.set_icon(Some(tray_icon_image(
        tray_icon_kind(status),
        tray_scale_factor_for_app(app),
    ))) {
        write_shell_log(&format!("tray icon refresh failed: {err}"));
    }
    let tooltip = tray_tooltip(status, ui_locale_for_app(app));
    if let Err(err) = tray.set_tooltip(Some(&tooltip)) {
        write_shell_log(&format!("tray tooltip refresh failed: {err}"));
    }
}

fn emit_tray_status_for_app<R: Runtime>(app: &AppHandle<R>, status: &TrayStatus) {
    let _ = app.emit(TRAY_STATUS_EVENT, status.clone());
    // App-wide emit already reaches the tray WebView; do not deliver twice.
}

fn request_tray_panel_from_event<R: Runtime>(app: &AppHandle<R>) {
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if let Err(err) = show_tray_panel_for_app(&app) {
            write_shell_log(&format!("tray panel show failed: {err}"));
        }
    });
}

fn show_tray_panel_for_app<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    // Native Win32 tray menu handles right-click quick actions with zero WebView2
    // memory overhead. Left-click opens/recreates the main window directly.
    show_main_window(app);
    Ok(())
}

fn hide_tray_panel_for_app<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    if let Some(window) = app.get_webview_window(TRAY_PANEL_LABEL) {
        window
            .close()
            .map_err(|err| format!("tray panel close failed: {err}"))?;
    }
    Ok(())
}

#[cfg_attr(not(test), allow(dead_code))]
fn tray_panel_size_for_work_area(work_width: f64, work_height: f64) -> (f64, f64) {
    (
        TRAY_PANEL_WIDTH.min((work_width - 2.0 * TRAY_PANEL_MARGIN).max(1.0)),
        TRAY_PANEL_HEIGHT.min((work_height - 2.0 * TRAY_PANEL_MARGIN).max(1.0)),
    )
}

#[cfg_attr(not(test), allow(dead_code))]
fn tray_panel_position_for_work_area(
    work_x: f64,
    work_y: f64,
    work_width: f64,
    work_height: f64,
    panel_width: f64,
    panel_height: f64,
    margin: f64,
) -> (f64, f64) {
    let x = work_x + (work_width - panel_width - margin).max(0.0);
    let y = work_y + (work_height - panel_height - margin).max(0.0);
    (x.round(), y.round())
}

fn show_main_window_path<R: Runtime>(app: &AppHandle<R>, path: &str) -> Result<(), String> {
    show_main_window(app);
    let navigation = app.state::<PendingNavigationState>().queue(path);
    app.emit_to(MAIN_WINDOW_LABEL, TRAY_NAVIGATE_EVENT, navigation)
        .map_err(|err| format!("main window navigation event failed: {err}"))
}

fn handle_tray_action<R: Runtime>(app: &AppHandle<R>, action: &str) -> Result<(), String> {
    match action.trim() {
        "toggle_live" | "start_live" => toggle_live_recording_from_shell(app),
        "open_meetings" => {
            show_main_window_path(app, "/meetings")?;
            hide_tray_panel_for_app(app)
        }
        "open_youtube" => {
            show_main_window_path(app, "/youtube")?;
            hide_tray_panel_for_app(app)
        }
        "open_file" => {
            show_main_window_path(app, "/file")?;
            hide_tray_panel_for_app(app)
        }
        "open_settings" => {
            show_main_window_path(app, "/settings")?;
            hide_tray_panel_for_app(app)
        }
        "open_recent" | "show_window" => {
            show_main_window(app);
            hide_tray_panel_for_app(app)
        }
        "restart_backend" => {
            restart_backend_from_shell(app);
            hide_tray_panel_for_app(app)
        }
        "restart_app" => {
            EXPLICIT_SHELL_EXIT_REQUESTED.store(true, Ordering::SeqCst);
            let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellRestartApp");
            if stopped > 0 {
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) before shell app restart"
                ));
            }
            write_shell_log("application restart requested from tray panel");
            app.request_restart();
            Ok(())
        }
        "quit" => {
            EXPLICIT_SHELL_EXIT_REQUESTED.store(true, Ordering::SeqCst);
            let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellQuit");
            if stopped > 0 {
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) before shell quit"
                ));
            }
            app.exit(0);
            Ok(())
        }
        "hide" => hide_tray_panel_for_app(app),
        copy_action if copy_action.starts_with("copy_transcript:") => {
            let transcript_id = copy_action
                .strip_prefix("copy_transcript:")
                .unwrap_or_default()
                .trim();
            copy_recent_transcript_result(app, transcript_id)
        }
        other => Err(format!("unsupported tray action: {other}")),
    }
}

fn toggle_live_recording_from_shell<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    let manager = app.state::<BackendManager>();
    let backend_status = manager.ensure_started();
    if !backend_status.ready {
        return Err(format!(
            "backend is not ready for live recording: {}",
            backend_status.message
        ));
    }

    let current = tray_status_for_app(app);
    let (path, active, mode) = if current.recording_active {
        ("/api/live-mic/stop-request", false, "transcribing")
    } else {
        ("/api/live-mic/start", true, "initializing")
    };
    request_backend_json(&manager.access(), "POST", path)?;
    update_tray_status_for_app(app, |state| {
        state.recording_active = active;
        state.recording_mode = mode.to_string();
    });
    Ok(())
}

fn normalize_tray_recording_mode(raw: Option<&str>, active: bool) -> String {
    let mode = raw.unwrap_or_default().trim().to_ascii_lowercase();
    match mode.as_str() {
        "initializing" | "recording" | "transcribing" | "idle" | "hidden" => mode,
        _ if active => "recording".to_string(),
        _ => "idle".to_string(),
    }
}

fn sanitize_update_field(value: &str, max_chars: usize) -> String {
    let collapsed = value.split_whitespace().collect::<Vec<_>>().join(" ");
    if max_chars == 0 || collapsed.chars().count() <= max_chars {
        return collapsed;
    }
    if max_chars <= 3 {
        return ".".repeat(max_chars);
    }
    let mut truncated = collapsed
        .chars()
        .take(max_chars.saturating_sub(3))
        .collect::<String>();
    truncated.push_str("...");
    truncated
}

fn fetch_recent_transcript_ids(access: &BackendAccess) -> Result<Vec<String>, String> {
    let value = request_backend_json(access, "GET", "/api/transcripts/recent")?;
    recent_transcript_ids_from_value(&value)
}

fn recent_transcript_ids_from_value(value: &Value) -> Result<Vec<String>, String> {
    let items = value
        .get("items")
        .and_then(Value::as_array)
        .ok_or_else(|| "backend transcript list did not include items".to_string())?;
    let mut ids = Vec::new();

    for item in items {
        let status = value_string(item, "status");
        if !status.eq_ignore_ascii_case("completed") {
            continue;
        }
        let id = value_string(item, "id");
        if !is_safe_transcript_id(&id) {
            continue;
        }
        ids.push(id);
        if ids.len() >= TRAY_RECENT_TRANSCRIPT_LIMIT {
            break;
        }
    }

    Ok(ids)
}

fn copy_recent_transcript_from_shell<R: Runtime>(app: &AppHandle<R>, transcript_id: &str) -> bool {
    copy_recent_transcript_result(app, transcript_id).is_ok()
}

fn copy_recent_transcript_result<R: Runtime>(
    app: &AppHandle<R>,
    transcript_id: &str,
) -> Result<(), String> {
    if !is_safe_transcript_id(transcript_id) {
        write_shell_log("recent transcript copy skipped: invalid transcript id");
        return Err("transcript_unavailable".into());
    }
    let manager = app.state::<BackendManager>();
    let status = manager.ensure_started();
    if !status.ready {
        write_shell_log("recent transcript copy skipped: backend unavailable");
        return Err("transcript_unavailable".into());
    }
    let path = format!("/api/transcripts/{transcript_id}/copy");
    let value = match request_backend_json(&manager.access(), "GET", &path) {
        Ok(value) => value,
        Err(_) => {
            write_shell_log("recent transcript copy failed: durable read unavailable");
            return Err("transcript_unavailable".into());
        }
    };
    let content = validated_tray_copy_content(&value, transcript_id).map_err(|code| {
        write_shell_log(&format!("recent transcript copy skipped: {code}"));
        code.to_string()
    })?;
    match copy_text_to_clipboard(app, content) {
        Ok(()) => {
            write_shell_log("tray_copy outcome=success");
            Ok(())
        }
        Err(err) => {
            write_shell_log(&format!("recent transcript clipboard copy failed: {err}"));
            Err("clipboard_unavailable".into())
        }
    }
}

fn validated_tray_copy_content<'a>(
    value: &'a Value,
    transcript_id: &str,
) -> Result<&'a str, &'static str> {
    if value.get("id").and_then(Value::as_str) != Some(transcript_id) {
        return Err("transcript_unavailable");
    }
    if value.get("status").and_then(Value::as_str) != Some("completed") {
        return Err("transcript_not_completed");
    }
    let content = value
        .get("content")
        .and_then(Value::as_str)
        .unwrap_or_default();
    if content.contains('\0') {
        // CF_UNICODETEXT terminates at NUL. Reject before touching the clipboard
        // instead of reporting success for silently truncated content.
        return Err("transcript_unsupported_text");
    }
    if content.trim().is_empty() {
        return Err("transcript_empty");
    }
    // Preserve the final text exactly, including deliberate formatting.
    Ok(content)
}

fn value_string(value: &Value, key: &str) -> String {
    value
        .get(key)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .to_string()
}

fn is_safe_transcript_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 160
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
}

fn sanitize_shell_log_token(value: &str) -> String {
    value
        .chars()
        .take(180)
        .map(|ch| {
            if ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '.' | ':' | '/' | '=') {
                ch
            } else {
                '_'
            }
        })
        .collect()
}

#[cfg(windows)]
fn copy_text_to_clipboard<R: Runtime>(app: &AppHandle<R>, text: &str) -> Result<(), String> {
    let owner = app
        .get_webview_window(MAIN_WINDOW_LABEL)
        .or_else(|| app.get_webview_window(TRAY_PANEL_LABEL))
        .ok_or_else(|| "clipboard owner window unavailable".to_string())?
        .hwnd()
        .map_err(|_| "clipboard owner window unavailable".to_string())?;
    copy_text_to_clipboard_with_owner(owner.0 as _, text)
}

#[cfg(any(windows, test))]
fn retry_clipboard_open(
    mut try_open: impl FnMut() -> bool,
    mut wait: impl FnMut(Duration),
) -> bool {
    const ATTEMPTS: usize = 10;
    for attempt in 0..ATTEMPTS {
        if try_open() {
            return true;
        }
        if attempt + 1 < ATTEMPTS {
            wait(Duration::from_millis(20));
        }
    }
    false
}

#[cfg(windows)]
fn copy_text_to_clipboard_with_owner(
    owner: windows_sys::Win32::Foundation::HWND,
    text: &str,
) -> Result<(), String> {
    if owner.is_null() {
        return Err("clipboard owner window unavailable".to_string());
    }
    let wide: Vec<u16> = text.encode_utf16().chain(std::iter::once(0)).collect();
    let byte_len = wide.len() * std::mem::size_of::<u16>();
    unsafe {
        let handle = GlobalAlloc(GMEM_MOVEABLE, byte_len);
        if handle.is_null() {
            return Err("could not allocate clipboard memory".to_string());
        }
        let locked = GlobalLock(handle) as *mut u16;
        if locked.is_null() {
            let _ = GlobalFree(handle);
            return Err("could not lock clipboard memory".to_string());
        }
        std::ptr::copy_nonoverlapping(wide.as_ptr(), locked, wide.len());
        let _ = GlobalUnlock(handle);

        // EmptyClipboard makes this window the clipboard owner. Passing NULL
        // leaves no owner and causes SetClipboardData to fail on Windows.
        // Clipboard history/RDP can hold the clipboard briefly. Only retry
        // acquisition, on the copy worker; never repeat EmptyClipboard/Set.
        if !retry_clipboard_open(|| OpenClipboard(owner) != 0, std::thread::sleep) {
            let _ = GlobalFree(handle);
            return Err("could not open clipboard".to_string());
        }
        if EmptyClipboard() == 0 {
            let _ = CloseClipboard();
            let _ = GlobalFree(handle);
            return Err("could not empty clipboard".to_string());
        }
        if SetClipboardData(CF_UNICODETEXT as u32, handle).is_null() {
            let _ = CloseClipboard();
            let _ = GlobalFree(handle);
            return Err("could not set clipboard data".to_string());
        }
        let _ = CloseClipboard();
    }
    Ok(())
}

#[cfg(not(windows))]
fn copy_text_to_clipboard<R: Runtime>(_app: &AppHandle<R>, _text: &str) -> Result<(), String> {
    Err("clipboard copy is only implemented on Windows".to_string())
}

fn should_show_tray_panel_for_event(event: &TrayIconEvent) -> bool {
    match event {
        TrayIconEvent::Click {
            button,
            button_state,
            ..
        } => should_show_tray_panel_for_click(*button, Some(*button_state)),
        TrayIconEvent::DoubleClick { button, .. } => {
            should_show_tray_panel_for_click(*button, None)
        }
        _ => false,
    }
}

fn should_show_tray_panel_for_click(
    button: MouseButton,
    button_state: Option<MouseButtonState>,
) -> bool {
    matches!(button, MouseButton::Left | MouseButton::Right)
        && button_state
            .map(|state| state == MouseButtonState::Up)
            .unwrap_or(true)
}

#[cfg(test)]
fn should_show_window_for_tray_click(
    button: MouseButton,
    button_state: Option<MouseButtonState>,
) -> bool {
    should_show_tray_panel_for_click(button, button_state)
}

fn status_from_state(state: &BackendState, ready: bool) -> BackendStatus {
    // While a managed child is detached for termination the shell still owns
    // that lifecycle: report it as a managed backend that is (re)starting, so
    // callers wait instead of treating the port as free or external.
    let terminating = state.terminating.is_some();
    let ready = ready && !terminating;
    BackendStatus {
        base_url: state.base_url.clone(),
        running: ready || state.child.is_some() || terminating,
        ready,
        starting: !ready && (terminating || (state.child.is_some() && state.started_at.is_some())),
        managed: state.child.is_some() || terminating,
        pid: state.child.as_ref().map(Child::id),
        message: state.message.clone(),
        runtime_mode: "tauri-supervised".to_string(),
        launch_kind: if ready && state.child.is_none() {
            "external".to_string()
        } else {
            state.launch_kind.clone()
        },
    }
}

fn refresh_child_state(state: &mut BackendState) {
    if let Some(child) = state.child.as_mut() {
        match child.try_wait() {
            Ok(Some(status)) => {
                let pid = child.id();
                let pid_hash = diagnostic_process_id_hash(pid);
                let launch_kind = state.launch_kind.clone();
                write_backend_exit_metadata(pid, &launch_kind, &status.to_string());
                let stopped = audio_sidecar_client::shutdown_all_audio_sidecars(
                    "managedBackendExitedUnexpectedly",
                );
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) after unexpected backend exit pid_hash={pid_hash}"
                ));
                state.message = format!("Managed backend exited with {status}");
                state.child = None;
                state.job = None;
                state.started_at = None;
                state.unhealthy_since = None;
                state.launch_kind = "none".to_string();
            }
            Ok(None) => {}
            Err(err) => {
                let pid = child.id();
                let pid_hash = diagnostic_process_id_hash(pid);
                let launch_kind = state.launch_kind.clone();
                write_backend_exit_metadata(pid, &launch_kind, &format!("inspect failed: {err}"));
                let stopped = audio_sidecar_client::shutdown_all_audio_sidecars(
                    "managedBackendInspectionFailed",
                );
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) after backend inspection failure pid_hash={pid_hash}"
                ));
                state.message = format!("Failed to inspect backend process: {err}");
                state.child = None;
                state.job = None;
                state.started_at = None;
                state.unhealthy_since = None;
                state.launch_kind = "none".to_string();
            }
        }
    }
}

/// Lock-held phase 1: detach the child, its kill job, and the access needed
/// for graceful shutdown, and publish the `terminating` generation. Must be
/// short; no I/O happens here.
fn begin_managed_termination(
    state: &mut BackendState,
    message: &str,
) -> (ManagedBackendTermination, u64) {
    debug_assert!(state.terminating.is_none(), "one termination at a time");
    state.termination_generation = state.termination_generation.wrapping_add(1);
    let generation = state.termination_generation;
    state.terminating = Some(generation);
    state.message = message.to_string();
    let termination = ManagedBackendTermination {
        child: state.child.take(),
        job: state.job.take(),
        access: BackendAccess {
            base_url: state.base_url.clone(),
            session_token: state.session_token.clone(),
            benchmark_activation_enabled: benchmark_activation_enabled(),
        },
    };
    (termination, generation)
}

/// Lock-held phase 3: clear lifecycle bookkeeping for the detached child and
/// release the `terminating` marker owned by `generation`.
fn finish_managed_termination(state: &mut BackendState, generation: u64) {
    if state.terminating != Some(generation) {
        return;
    }
    state.terminating = None;
    state.job = None;
    state.started_at = None;
    state.unhealthy_since = None;
    state.launch_kind = "none".to_string();
}

/// Lock-free phase 2: the blocking stop. Audio drains before the backend is
/// asked to stop and again after it exited (or exhausted the kill path).
fn terminate_managed_child(termination: ManagedBackendTermination) {
    let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("managedBackendReplacement");
    if stopped > 0 {
        write_shell_log(&format!(
            "stopped {stopped} audio sidecar(s) before managed backend replacement"
        ));
    }
    let ManagedBackendTermination {
        child,
        mut job,
        access,
    } = termination;
    if let Some(mut child) = child {
        let pid = child.id();
        let pid_hash = diagnostic_process_id_hash(pid);
        let graceful_requested = match request_backend_shutdown(&access) {
            Ok(()) => {
                write_shell_log(&format!(
                    "graceful managed backend shutdown requested pid_hash={pid_hash}"
                ));
                true
            }
            Err(err) => {
                write_shell_log(&format!(
                    "graceful managed backend shutdown unavailable pid_hash={pid_hash} error={err}"
                ));
                false
            }
        };
        let exited_gracefully = graceful_requested
            && wait_for_child_exit(&mut child, BACKEND_GRACEFUL_SHUTDOWN_TIMEOUT);
        if exited_gracefully {
            write_shell_log(&format!(
                "managed backend exited gracefully pid_hash={pid_hash}"
            ));
        } else {
            write_shell_log(&format!("terminating managed backend pid_hash={pid_hash}"));
            if let Err(err) = child.kill() {
                write_shell_log(&format!(
                    "managed backend primary kill failed pid_hash={pid_hash} error={err}"
                ));
                // Closing the Windows job handle is a second kill mechanism.
                job = None;
            }
            if !wait_for_child_exit(&mut child, BACKEND_TERMINATE_TIMEOUT) {
                job = None;
                let _ = child.kill();
                if !wait_for_child_exit(&mut child, Duration::from_millis(500)) {
                    write_shell_log(&format!(
                        "managed backend did not exit before termination deadline pid_hash={pid_hash}"
                    ));
                }
            }
        }
    }
    // The initial drain prevents active audio from outliving the backend. A start already
    // accepted before that drain can be waiting on its lifecycle lane, and a start from the
    // shutdown window can complete afterward. Drain once more only after the managed process has
    // exited or exhausted the kill path. The lifecycle epoch rejects the old generation while a
    // genuinely new generation remains free to start after this barrier.
    let stopped =
        audio_sidecar_client::shutdown_all_audio_sidecars("managedBackendReplacementFinal");
    if stopped > 0 {
        write_shell_log(&format!(
            "stopped {stopped} audio sidecar(s) after managed backend replacement"
        ));
    }
    drop(job);
}

fn wait_for_child_exit(child: &mut Child, timeout: Duration) -> bool {
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) if started.elapsed() < timeout => {
                std::thread::sleep(BACKEND_TERMINATE_POLL_INTERVAL.min(timeout));
            }
            Ok(None) | Err(_) => return false,
        }
    }
}

fn select_backend_port(current_port: u16) -> u16 {
    if port_appears_free(current_port) {
        current_port
    } else if port_appears_free(DEFAULT_PORT) {
        DEFAULT_PORT
    } else {
        allocate_loopback_port().unwrap_or(DEFAULT_PORT)
    }
}

fn start_managed_backend(state: &mut BackendState, port: u16, message: &str) -> BackendStatus {
    let Some(config) = state.launch_config.as_ref() else {
        return status_from_state(state, false);
    };
    state.port = port;
    state.base_url = base_url(port);
    state.unhealthy_since = None;
    match spawn_backend(
        port,
        config.resource_dir.as_deref(),
        &config.app_version,
        &state.session_token,
        state.shell_ipc_config.as_ref(),
    ) {
        Ok((child, launch_kind)) => {
            let (job, job_warning) = attach_child_to_kill_job(&child);
            state.message = match job_warning {
                Some(warning) => format!("{message} ({launch_kind}); {warning}"),
                None => format!("{message} ({launch_kind})"),
            };
            state.job = job;
            state.started_at = Some(Instant::now());
            state.launch_kind = launch_kind;
            state.child = Some(child);
        }
        Err(err) => {
            state.message = format!("Failed to start backend: {err}");
            state.job = None;
            state.started_at = None;
            state.child = None;
            state.launch_kind = "none".to_string();
        }
    }
    // A freshly spawned backend is never immediately ready; readiness is confirmed on
    // the next supervisor tick, outside the lock, via health_ready().
    status_from_state(state, false)
}

fn managed_backend_start_timed_out(started_at: Option<Instant>, now: Instant) -> bool {
    started_at
        .map(|started_at| now.duration_since(started_at) >= backend_start_timeout())
        .unwrap_or(false)
}

fn managed_backend_unhealthy_timed_out(unhealthy_since: Option<Instant>, now: Instant) -> bool {
    unhealthy_since
        .map(|started_at| now.duration_since(started_at) >= backend_unhealthy_timeout())
        .unwrap_or(false)
}

fn backend_start_timeout() -> Duration {
    env::var(BACKEND_START_TIMEOUT_ENV)
        .ok()
        .and_then(|value| value.trim().parse::<u64>().ok())
        .filter(|value| *value > 0)
        .map(Duration::from_millis)
        .unwrap_or(BACKEND_START_TIMEOUT)
}

fn backend_unhealthy_timeout() -> Duration {
    env_duration_ms(
        BACKEND_UNHEALTHY_TIMEOUT_ENV,
        BACKEND_UNHEALTHY_TIMEOUT,
        Duration::from_secs(2),
        Duration::from_secs(300),
    )
}

fn env_duration_ms(
    name: &str,
    default: Duration,
    minimum: Duration,
    maximum: Duration,
) -> Duration {
    env::var(name)
        .ok()
        .and_then(|value| value.trim().parse::<u64>().ok())
        .map(Duration::from_millis)
        .map(|duration| duration.clamp(minimum, maximum))
        .unwrap_or(default)
}

fn force_managed_backend() -> bool {
    env::var(FORCE_MANAGED_BACKEND_ENV)
        .map(|value| {
            matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes"
            )
        })
        .unwrap_or(false)
}

fn resolve_session_token() -> String {
    env::var(SESSION_TOKEN_ENV)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
        .unwrap_or_else(|| uuid::Uuid::new_v4().simple().to_string())
}

fn shell_ipc_env_pairs(
    shell_ipc_config: Option<&shell_ipc::ShellIpcConfig>,
) -> Vec<(&'static str, String)> {
    shell_ipc_config
        .map(|config| {
            vec![
                (SHELL_IPC_PIPE_ENV, config.pipe_name.clone()),
                (SHELL_IPC_TOKEN_ENV, config.token.clone()),
                (SHELL_IPC_API_VERSION_ENV, "1".to_string()),
            ]
        })
        .unwrap_or_default()
}

#[cfg(all(windows, test))]
fn acquire_single_instance_guard(name: &str) -> Result<SingleInstanceGuard, String> {
    acquire_single_instance_guard_with_youtube_request(name, None)
}

#[cfg(windows)]
fn acquire_single_instance_guard_with_youtube_request(
    name: &str,
    youtube_request: Option<&YoutubeDeepLinkRequest>,
) -> Result<SingleInstanceGuard, String> {
    let started_at_ms = timestamp_millis();
    let wide_name = wide_null(name);
    let wide_show_event_name = wide_null(&format!("{name}.ShowMainWindow"));
    unsafe {
        let handle = CreateMutexW(std::ptr::null(), 1, wide_name.as_ptr());
        if handle.is_null() {
            return Err(format!(
                "single-instance mutex creation failed: {}",
                std::io::Error::last_os_error()
            ));
        }

        if GetLastError() == ERROR_ALREADY_EXISTS {
            let _ = CloseHandle(handle);
            let handoff = youtube_request
                .map(|request| enqueue_single_instance_deep_link(name, request))
                .transpose();
            let show_event = CreateEventW(std::ptr::null(), 0, 0, wide_show_event_name.as_ptr());
            if show_event.is_null() {
                return Err(format!(
                    "another Scriber desktop instance is already running; main-window restore signal failed: {}",
                    std::io::Error::last_os_error()
                ));
            }
            let signaled = SetEvent(show_event) != 0;
            let signal_error = if signaled {
                None
            } else {
                Some(std::io::Error::last_os_error())
            };
            let _ = CloseHandle(show_event);
            return if signaled {
                match handoff {
                    Ok(Some(())) => Err(
                        "another Scriber desktop instance is already running; queued a validated YouTube browser handoff and requested its main window"
                            .to_string(),
                    ),
                    Ok(None) => Err(
                        "another Scriber desktop instance is already running; requested its main window"
                            .to_string(),
                    ),
                    Err(error) => Err(format!(
                        "another Scriber desktop instance is already running; YouTube browser handoff failed ({error}); requested its main window"
                    )),
                }
            } else {
                Err(format!(
                    "another Scriber desktop instance is already running; main-window restore signal failed: {}",
                    signal_error.expect("signal error is present")
                ))
            };
        }

        let show_event = CreateEventW(std::ptr::null(), 0, 0, wide_show_event_name.as_ptr());
        if show_event.is_null() {
            let error = std::io::Error::last_os_error();
            let _ = ReleaseMutex(handle);
            let _ = CloseHandle(handle);
            return Err(format!(
                "single-instance show event creation failed: {error}"
            ));
        }

        Ok(SingleInstanceGuard {
            handle,
            show_event,
            started_at_ms,
        })
    }
}

#[cfg(not(windows))]
fn acquire_single_instance_guard(_name: &str) -> Result<SingleInstanceGuard, String> {
    Ok(SingleInstanceGuard)
}

#[cfg(not(windows))]
fn acquire_single_instance_guard_with_youtube_request(
    name: &str,
    _youtube_request: Option<&YoutubeDeepLinkRequest>,
) -> Result<SingleInstanceGuard, String> {
    acquire_single_instance_guard(name)
}

#[cfg(windows)]
fn start_single_instance_show_listener<R: Runtime>(app: AppHandle<R>) {
    // HANDLE is an opaque pointer in windows-sys. Preserve only its numeric
    // value across the thread boundary; the managed guard owns its lifetime.
    let guard = app.state::<SingleInstanceGuard>();
    let show_event_value = guard.show_event as usize;
    let started_at_ms = guard.started_at_ms;
    std::thread::spawn(move || loop {
        let show_event = show_event_value as HANDLE;
        let wait_result = unsafe { WaitForSingleObject(show_event, INFINITE) };
        if wait_result != WAIT_OBJECT_0 {
            write_shell_log(&format!(
                "single-instance main-window listener stopped wait_result={wait_result}"
            ));
            break;
        }
        write_shell_log("single-instance main-window restore requested");
        let requests = drain_single_instance_deep_links(SINGLE_INSTANCE_MUTEX_NAME, started_at_ms);
        if requests.is_empty() {
            show_main_window(&app);
            continue;
        }
        for request in requests {
            if let Err(error) = queue_youtube_deep_link_navigation(&app, &request, true) {
                write_shell_log(&format!(
                    "YouTube browser handoff navigation failed: {error}"
                ));
                show_main_window(&app);
            }
        }
    });
}

#[cfg(not(windows))]
fn start_single_instance_show_listener<R: Runtime>(_app: AppHandle<R>) {}

#[cfg(windows)]
fn wide_null(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(std::iter::once(0)).collect()
}

#[cfg(windows)]
fn desktop_autostart_status() -> DesktopAutostartStatus {
    let expected_command = match env::current_exe() {
        Ok(exe) => autostart_command_for_exe(&exe),
        Err(err) => {
            return DesktopAutostartStatus {
                enabled: false,
                available: true,
                message: format!("Could not resolve current desktop executable: {err}"),
            };
        }
    };

    match read_autostart_value(AUTOSTART_REGISTRY_SUBKEY, AUTOSTART_REGISTRY_VALUE) {
        Ok(Some(command)) => {
            let enabled = autostart_commands_match(&command, &expected_command);
            DesktopAutostartStatus {
                enabled,
                available: true,
                message: if enabled {
                    "Desktop autostart is enabled".to_string()
                } else {
                    "Desktop autostart points to a different Scriber command".to_string()
                },
            }
        }
        Ok(None) => DesktopAutostartStatus {
            enabled: false,
            available: true,
            message: "Desktop autostart is disabled".to_string(),
        },
        Err(err) => DesktopAutostartStatus {
            enabled: false,
            available: true,
            message: err,
        },
    }
}

#[cfg(not(windows))]
fn desktop_autostart_status() -> DesktopAutostartStatus {
    DesktopAutostartStatus {
        enabled: false,
        available: false,
        message: "Desktop autostart is only available on Windows".to_string(),
    }
}

#[cfg(windows)]
fn set_desktop_autostart_enabled(enabled: bool) -> Result<(), String> {
    let key = create_registry_key(AUTOSTART_REGISTRY_SUBKEY, KEY_SET_VALUE)?;
    let value_name = wide_null(AUTOSTART_REGISTRY_VALUE);
    unsafe {
        if enabled {
            let command =
                autostart_command_for_exe(&env::current_exe().map_err(|err| {
                    format!("Could not resolve current desktop executable: {err}")
                })?);
            let data = wide_null(&command);
            let bytes = data.len() * std::mem::size_of::<u16>();
            let status = RegSetValueExW(
                key.handle,
                value_name.as_ptr(),
                0,
                REG_SZ,
                data.as_ptr() as *const u8,
                bytes as u32,
            );
            if status != ERROR_SUCCESS {
                return Err(format_registry_error("set desktop autostart", status));
            }
        } else {
            let status = RegDeleteValueW(key.handle, value_name.as_ptr());
            if status != ERROR_SUCCESS && status != ERROR_FILE_NOT_FOUND {
                return Err(format_registry_error("disable desktop autostart", status));
            }
        }
    }
    Ok(())
}

#[cfg(not(windows))]
fn set_desktop_autostart_enabled(_enabled: bool) -> Result<(), String> {
    Err("Desktop autostart is only available on Windows".to_string())
}

#[cfg(windows)]
fn read_autostart_value(subkey: &str, value_name: &str) -> Result<Option<String>, String> {
    let key = open_registry_key(subkey, KEY_READ | KEY_QUERY_VALUE)?;
    let value_name = wide_null(value_name);
    unsafe {
        let mut value_type = 0;
        let mut bytes = 0;
        let status = RegQueryValueExW(
            key.handle,
            value_name.as_ptr(),
            std::ptr::null(),
            &mut value_type,
            std::ptr::null_mut(),
            &mut bytes,
        );
        if status == ERROR_FILE_NOT_FOUND {
            return Ok(None);
        }
        if status != ERROR_SUCCESS {
            return Err(format_registry_error("read desktop autostart", status));
        }
        if value_type != REG_SZ {
            return Ok(Some(String::new()));
        }

        let mut data = vec![0u16; bytes as usize / std::mem::size_of::<u16>()];
        let status = RegQueryValueExW(
            key.handle,
            value_name.as_ptr(),
            std::ptr::null(),
            &mut value_type,
            data.as_mut_ptr() as *mut u8,
            &mut bytes,
        );
        if status != ERROR_SUCCESS {
            return Err(format_registry_error("read desktop autostart", status));
        }
        while data.last() == Some(&0) {
            data.pop();
        }
        Ok(Some(String::from_utf16_lossy(&data)))
    }
}

#[cfg(windows)]
fn open_registry_key(subkey: &str, access: u32) -> Result<RegistryKey, String> {
    let subkey = wide_null(subkey);
    let mut handle: HKEY = std::ptr::null_mut();
    unsafe {
        let status = RegOpenKeyExW(HKEY_CURRENT_USER, subkey.as_ptr(), 0, access, &mut handle);
        if status != ERROR_SUCCESS {
            return Err(format_registry_error("open desktop autostart key", status));
        }
    }
    Ok(RegistryKey { handle })
}

#[cfg(windows)]
fn create_registry_key(subkey: &str, access: u32) -> Result<RegistryKey, String> {
    let subkey = wide_null(subkey);
    let mut handle: HKEY = std::ptr::null_mut();
    unsafe {
        let status = RegCreateKeyExW(
            HKEY_CURRENT_USER,
            subkey.as_ptr(),
            0,
            std::ptr::null(),
            REG_OPTION_NON_VOLATILE,
            access,
            std::ptr::null(),
            &mut handle,
            std::ptr::null_mut(),
        );
        if status != ERROR_SUCCESS {
            return Err(format_registry_error(
                "create desktop autostart key",
                status,
            ));
        }
    }
    Ok(RegistryKey { handle })
}

fn autostart_command_for_exe(exe: &Path) -> String {
    format!("\"{}\"", exe.display())
}

fn autostart_commands_match(configured: &str, expected: &str) -> bool {
    normalize_autostart_command(configured) == normalize_autostart_command(expected)
}

fn normalize_autostart_command(command: &str) -> String {
    command.trim().trim_matches('"').trim().to_ascii_lowercase()
}

#[cfg(windows)]
fn format_registry_error(operation: &str, status: u32) -> String {
    format!(
        "Could not {operation}: {}",
        std::io::Error::from_raw_os_error(status as i32)
    )
}

fn refresh_global_hotkey_for_app<R: Runtime>(
    app: &AppHandle<R>,
) -> Result<DesktopHotkeyStatus, String> {
    let hotkey_state = app.state::<DesktopHotkeyState>();
    let _registration_guard = lock_unpoisoned(&hotkey_state.registration);
    refresh_global_hotkey_for_app_locked(app, &hotkey_state)
}

fn refresh_global_hotkey_for_app_locked<R: Runtime>(
    app: &AppHandle<R>,
    hotkey_state: &DesktopHotkeyState,
) -> Result<DesktopHotkeyStatus, String> {
    if !tauri_global_hotkey_enabled() {
        let _ = app.global_shortcut().unregister_all();
        hotkey_state.set_unregistered(
            "toggle".to_string(),
            false,
            format!("Global hotkey disabled via {TAURI_GLOBAL_HOTKEY_ENV}"),
        );
        return Ok(hotkey_state.status());
    }

    if hotkey_state.is_capture_suspended() {
        let _ = app.global_shortcut().unregister_all();
        hotkey_state.set_capture_suspended(
            true,
            "Global hotkey suspended while recording a new shortcut".to_string(),
        );
        return Ok(hotkey_state.status());
    }

    let manager = app.state::<BackendManager>();
    let status = manager.ensure_started();
    if !status.ready {
        let message = format!(
            "Backend is not ready for global hotkey registration: {}",
            status.message
        );
        hotkey_state.set_unregistered("toggle".to_string(), true, message.clone());
        return Err(message);
    }

    let access = manager.access();
    let config = fetch_backend_hotkey_config(&access)?;
    if config.hotkey.is_empty() {
        let _ = app.global_shortcut().unregister_all();
        hotkey_state.set_unregistered(config.mode, true, "No global hotkey configured".to_string());
        return Ok(hotkey_state.status());
    }

    if hotkey_state.is_registered_config(
        &config.hotkey,
        &config.post_processing_hotkey,
        config.post_processing_enabled,
        &config.meeting_hotkey,
        &config.mode,
    ) {
        hotkey_state.configure_remote(app, config.remote_desktop_hotkeys)?;
        return Ok(hotkey_state.status());
    }

    hotkey_state.stop_remote();
    if let Err(err) = app.global_shortcut().unregister_all() {
        let message = format!("Could not clear previous global shortcuts: {err}");
        hotkey_state.set_unregistered(config.mode, true, message.clone());
        return Err(message);
    }
    if let Err(err) = app.global_shortcut().register(config.hotkey.as_str()) {
        let message = format!(
            "Could not register global hotkey '{}': {err}",
            config.hotkey
        );
        hotkey_state.set_unregistered(config.mode, true, message.clone());
        return Err(message);
    }

    let OptionalHotkeyRegistration {
        post_processing_hotkey,
        meeting_hotkey,
        meeting_fallback,
        errors: registration_errors,
    } = register_optional_hotkeys(&config, |hotkey| {
        app.global_shortcut()
            .register(hotkey)
            .map_err(|err| err.to_string())
    });
    let post_hotkey_registered = !post_processing_hotkey.is_empty();

    let message = format!(
        "Global hotkey registered: {} ({}){}{}",
        config.hotkey,
        config.mode,
        if post_hotkey_registered {
            format!(", post-processing: {}", post_processing_hotkey)
        } else {
            String::new()
        },
        if meeting_hotkey.is_empty() {
            String::new()
        } else if meeting_fallback {
            format!(", meeting fallback: {}", meeting_hotkey)
        } else {
            format!(", meeting: {}", meeting_hotkey)
        },
    );
    let message = if registration_errors.is_empty() {
        message
    } else {
        format!("{message}; incomplete: {}", registration_errors.join("; "))
    };
    write_shell_log(&message);
    hotkey_state.set_registered(
        config.hotkey,
        if post_hotkey_registered {
            post_processing_hotkey
        } else {
            String::new()
        },
        post_hotkey_registered,
        meeting_hotkey,
        config.mode,
        message.clone(),
    );
    hotkey_state.configure_remote(app, config.remote_desktop_hotkeys)?;
    // The primary shortcut is installed at this point. Optional shortcut
    // conflicts are a stable degraded state, not a startup/authentication
    // failure: returning success prevents the supervisor from tearing down and
    // rebuilding every working shortcut on each retry tick. A later explicit
    // refresh can still retry the unavailable optional shortcut.
    Ok(hotkey_state.status())
}

fn handle_global_shortcut_event(app: &AppHandle, shortcut: &Shortcut, event_state: ShortcutState) {
    handle_shortcut_id_event(app, shortcut.id(), event_state);
}

fn handle_shortcut_id_event<R: Runtime>(
    app: &AppHandle<R>,
    shortcut_id: u32,
    event_state: ShortcutState,
) {
    // Capture QPC at the actual Tauri callback boundary. The marker is inert
    // unless the explicit benchmark run-id environment contract was present
    // when this installed process started.
    let benchmark_callback_qpc = app
        .try_state::<BenchmarkHotkeyState>()
        .and_then(|state| state.callback_qpc_snapshot());
    let Some(action) = app
        .try_state::<DesktopHotkeyState>()
        .and_then(|state| state.action_for_event(shortcut_id, event_state, Instant::now()))
    else {
        return;
    };
    let path = action.path;
    let benchmark_marker = if should_attach_benchmark_hotkey_marker(path, false) {
        match app.try_state::<BenchmarkHotkeyState>().map(|state| {
            state.capture_callback_marker(
                benchmark_callback_qpc,
                matches!(path, "/api/live-mic/start" | "/api/live-mic/toggle"),
            )
        }) {
            Some(Ok(marker)) => marker,
            Some(Err(err)) => {
                write_shell_log(&format!(
                    "global hotkey benchmark activation rejected path={path}: {err}"
                ));
                return;
            }
            None => None,
        }
    } else {
        None
    };
    // Provider replay is a start-only benchmark. Route the accepted primary
    // shortcut directly to the strict start endpoint so toggle state cannot
    // consume or reinterpret its one-shot native marker.
    let path = if benchmark_marker
        .as_ref()
        .map(|marker| marker.provider_replay)
        .unwrap_or(false)
    {
        "/api/live-mic/start"
    } else {
        path
    };

    if let Some(workspace_path) = workspace_path_for_hotkey_action(path) {
        if let Err(err) = show_main_window_path(app, workspace_path) {
            write_shell_log(&format!(
                "meeting hotkey could not reveal the workspace: {err}"
            ));
        }
    }

    let app_handle = app.clone();
    let action_id = Uuid::new_v4();
    let received_at = Instant::now();
    std::thread::spawn(move || {
        let recording_active = tray_status_for_app(&app_handle).recording_active;
        let show_initializing_overlay =
            should_show_initializing_overlay_for_hotkey(path, recording_active);
        write_shell_log(&format!(
            "hotkey_dispatch action_id={action_id} edge={event_state:?} path={path} recording_active={recording_active} queue_ms={} outcome=started",
            received_at.elapsed().as_millis(),
        ));
        if show_initializing_overlay {
            // Fire overlay preview concurrently so WebView2 UI-thread scheduling
            // never blocks hotkey HTTP dispatch to the backend.
            std::thread::spawn(move || {
                let preview_revision = match native_overlay::handle_shell_command_on_ui_thread(
                    "overlayShow",
                    &json!({ "mode": "initializing", "previewId": action_id.to_string() }),
                ) {
                    Ok(snapshot) if snapshot["previewApplied"] == true => {
                        snapshot["revision"].as_u64()
                    }
                    Ok(_) => None,
                    Err(err) => {
                        write_shell_log(&format!(
                            "global hotkey native overlay preview failed action_id={action_id}: {err}"
                        ));
                        None
                    }
                };
                write_shell_log(&format!(
                    "hotkey_preview action_id={action_id} revision={} outcome={}",
                    preview_revision.unwrap_or(0),
                    if preview_revision.is_some() {
                        "shown"
                    } else {
                        "skipped"
                    },
                ));
            });
        } else {
            write_shell_log(&format!(
                "hotkey_preview action_id={action_id} revision=0 outcome=skipped",
            ));
        }

        let Some(manager) = app_handle.try_state::<BackendManager>() else {
            write_shell_log(&format!("global hotkey ignored because backend manager is unavailable action_id={action_id}"));
            hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
            return;
        };
        let benchmark_body = if benchmark_marker
            .as_ref()
            .map(|marker| marker.provider_replay)
            .unwrap_or(false)
            || should_attach_benchmark_hotkey_marker(path, recording_active)
        {
            benchmark_marker.as_ref().map(|marker| {
                if marker.provider_replay {
                    json!({ "benchmarkActivationMarker": marker })
                } else {
                    json!({ "benchmarkHotkeyMarker": marker })
                }
            })
        } else {
            None
        };
        let request_body = action.request_body(benchmark_body);

        // Fast path: when the managed backend is already healthy and alive,
        // skip the synchronous GET /api/health roundtrip and post directly.
        if let Some(fast_access) = manager.fast_ready_access() {
            if let Ok(response) =
                post_backend_path_with_body(&fast_access, path, request_body.as_ref())
            {
                if response.get("pushToTalkIgnored").and_then(Value::as_bool) == Some(true) {
                    hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
                }
                write_shell_log(&format!(
                    "hotkey_dispatch action_id={action_id} path={path} elapsed_ms={} outcome=completed",
                    received_at.elapsed().as_millis()
                ));
                return;
            }
        }

        let mut status = manager.ensure_started();
        if should_wait_for_hotkey_backend(status.ready, status.starting) {
            let deadline = Instant::now() + Duration::from_secs(10);
            while should_wait_for_hotkey_backend(status.ready, status.starting)
                && Instant::now() < deadline
            {
                std::thread::sleep(Duration::from_millis(50));
                status = manager.ensure_started();
            }
        }
        if !status.ready && !status.running {
            write_shell_log(&format!(
                "global hotkey ignored because backend is not ready action_id={action_id}: {}",
                status.message
            ));
            hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
            return;
        }
        if !status.ready {
            write_shell_log(&format!(
                "global hotkey dispatch continuing through transient backend health miss: {}",
                status.message
            ));
        }
        let access = manager.access();
        match post_backend_path_with_body(&access, path, request_body.as_ref()) {
            Err(err) => {
                write_shell_log(&format!("global hotkey action failed action_id={action_id} path={path} elapsed_ms={}: {err}", received_at.elapsed().as_millis()));
                hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
            }
            Ok(response) => {
                if response.get("pushToTalkIgnored").and_then(Value::as_bool) == Some(true) {
                    // A release can reach Python before this delayed press.
                    // Retire only our preview, never a successor's overlay.
                    hide_hotkey_overlay_preview(show_initializing_overlay.then_some(action_id));
                }
                write_shell_log(&format!(
                    "hotkey_dispatch action_id={action_id} path={path} elapsed_ms={} outcome=completed",
                    received_at.elapsed().as_millis()
                ));
            }
        }
    });
}

fn hide_hotkey_overlay_preview(preview_id: Option<Uuid>) {
    if let Some(id) = preview_id {
        if let Err(err) = native_overlay::handle_shell_command_on_ui_thread(
            "overlayHide",
            &json!({ "expectedPreviewId": id.to_string() }),
        ) {
            write_shell_log(&format!(
                "hotkey preview cleanup failed action_id={id}: {err}"
            ));
        }
    }
}

fn workspace_path_for_hotkey_action(path: &str) -> Option<&'static str> {
    (path == MEETING_HOTKEY_BACKEND_PATH).then_some(MEETING_WORKSPACE_PATH)
}

fn should_attach_benchmark_hotkey_marker(path: &str, recording_active: bool) -> bool {
    !recording_active
        && matches!(
            path,
            "/api/live-mic/start"
                | "/api/live-mic/start-post-processing"
                | "/api/live-mic/toggle"
                | "/api/live-mic/toggle-post-processing"
        )
}

fn should_show_initializing_overlay_for_hotkey(path: &str, recording_active: bool) -> bool {
    !recording_active
        && matches!(
            path,
            "/api/live-mic/start" | "/api/live-mic/toggle" | "/api/live-mic/toggle-post-processing"
        )
}

fn should_wait_for_hotkey_backend(ready: bool, starting: bool) -> bool {
    !ready && starting
}

fn start_backend_supervisor(app: AppHandle) {
    std::thread::spawn(move || {
        let mut backend_status_changes = BackendStatusChangeTracker::default();
        let mut hotkey_refreshed_after_ready = false;
        let mut last_hotkey_refresh_error: Option<String> = None;
        let mut tray_refreshed_after_ready = false;
        let mut not_ready_ticks: u32 = 0;
        while let Some(manager) = app.try_state::<BackendManager>() {
            let status = manager.ensure_started();
            if backend_status_changes.observe(&status) {
                // The WebViews re-query the authoritative status/access. Never
                // put credentials, paths, or process identities in this event.
                let _ = app.emit("backend-status-changed", ());
            }
            if should_refresh_hotkey_after_backend_ready(status.ready, hotkey_refreshed_after_ready)
            {
                match refresh_global_hotkey_for_app(&app) {
                    Ok(_) => {
                        hotkey_refreshed_after_ready = hotkey_refresh_completed_after_attempt(
                            hotkey_refreshed_after_ready,
                            true,
                        );
                        last_hotkey_refresh_error = None;
                    }
                    Err(err) => {
                        hotkey_refreshed_after_ready = hotkey_refresh_completed_after_attempt(
                            hotkey_refreshed_after_ready,
                            false,
                        );
                        if last_hotkey_refresh_error.as_deref() != Some(err.as_str()) {
                            write_shell_log(&format!(
                                "global hotkey registration after backend ready failed; will retry: {err}"
                            ));
                            last_hotkey_refresh_error = Some(err);
                        }
                    }
                }
            }
            if status.ready && !tray_refreshed_after_ready {
                refresh_tray_menu_for_app(&app, "backend ready");
                tray_refreshed_after_ready = true;
            } else if !status.ready {
                hotkey_refreshed_after_ready = false;
                last_hotkey_refresh_error = None;
                tray_refreshed_after_ready = false;
            }
            let sleep_interval = if !status.ready {
                not_ready_ticks = not_ready_ticks.saturating_add(1);
                if not_ready_ticks <= 20 {
                    Duration::from_millis(50)
                } else if not_ready_ticks <= 40 {
                    Duration::from_millis(100)
                } else {
                    Duration::from_millis(250)
                }
            } else if !hotkey_refreshed_after_ready || !tray_refreshed_after_ready {
                not_ready_ticks = 0;
                Duration::from_millis(500)
            } else {
                not_ready_ticks = 0;
                BACKEND_SUPERVISOR_IDLE_INTERVAL
            };
            std::thread::sleep(sleep_interval);
        }
    });
}

fn start_native_device_event_monitor_for_app(
    app: AppHandle,
) -> Option<audio_devices::NativeDeviceEventMonitorHandle> {
    let raw_mode = env::var("SCRIBER_NATIVE_DEVICE_EVENTS").ok();
    let mode = audio_devices::native_device_events_mode_from_env(raw_mode.as_deref());
    let post_hints = mode == audio_devices::NativeDeviceEventsMode::Enabled;
    let app_for_event = app.clone();
    let mut observe_only_log_state = NativeDeviceObserveOnlyLogState::default();
    let on_event = move |event: audio_devices::NativeDeviceEvent| {
        if !post_hints {
            if let Some(message) = observe_only_log_state.maybe_summary(&event, Instant::now()) {
                write_shell_log(&message);
            }
            return;
        }

        let access = app_for_event.state::<BackendManager>().access();
        let body = event.to_backend_hint_body();
        match request_backend_json_with_body(
            &access,
            "POST",
            "/api/microphones/refresh",
            Some(&body),
        ) {
            Ok(_) => {
                audio_devices::record_native_device_event_post_result(&event, true, None);
                write_shell_log(&format!(
                    "native device event posted kind={} flow={} role={} endpoint_hash={}",
                    event.event_kind, event.flow, event.role, event.endpoint_id_hash
                ));
            }
            Err(err) => {
                audio_devices::record_native_device_event_post_result(
                    &event,
                    false,
                    Some(err.to_string()),
                );
                write_shell_log(&format!(
                    "native device event post failed kind={} flow={} error={err}",
                    event.event_kind, event.flow
                ));
            }
        }
    };
    let log = |message: String| write_shell_log(&message);
    match audio_devices::start_native_device_event_monitor(mode, on_event, log) {
        Ok(handle) => handle,
        Err(err) => {
            write_shell_log(&format!("native device event monitor unavailable: {err}"));
            None
        }
    }
}

fn should_refresh_hotkey_after_backend_ready(
    backend_ready: bool,
    hotkey_refreshed_after_ready: bool,
) -> bool {
    backend_ready && !hotkey_refreshed_after_ready
}

fn hotkey_refresh_completed_after_attempt(
    already_completed: bool,
    attempt_succeeded: bool,
) -> bool {
    already_completed || attempt_succeeded
}

fn tauri_global_hotkey_enabled() -> bool {
    env::var(TAURI_GLOBAL_HOTKEY_ENV)
        .map(|value| {
            !matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "0" | "false" | "no" | "off"
            )
        })
        .unwrap_or(true)
}

fn shortcut_id_for_hotkey(hotkey: &str) -> Option<u32> {
    hotkey
        .parse::<Shortcut>()
        .ok()
        .map(|shortcut| shortcut.id())
}

struct BackendHotkeyConfig {
    remote_desktop_hotkeys: bool,
    hotkey: String,
    post_processing_hotkey: String,
    post_processing_enabled: bool,
    meeting_hotkey: String,
    mode: String,
}

#[derive(Debug, PartialEq, Eq)]
struct OptionalHotkeyRegistration {
    post_processing_hotkey: String,
    meeting_hotkey: String,
    meeting_fallback: bool,
    errors: Vec<String>,
}

fn register_optional_hotkeys<F>(
    config: &BackendHotkeyConfig,
    mut register: F,
) -> OptionalHotkeyRegistration
where
    F: FnMut(&str) -> Result<(), String>,
{
    let mut errors = Vec::new();
    let post_requested = config.post_processing_enabled
        && !config.post_processing_hotkey.is_empty()
        && config.post_processing_hotkey != config.hotkey;
    let post_processing_hotkey = if post_requested {
        match register(&config.post_processing_hotkey) {
            Ok(()) => config.post_processing_hotkey.clone(),
            Err(err) => {
                errors.push(format!(
                    "post-processing hotkey '{}' is unavailable: {err}",
                    config.post_processing_hotkey
                ));
                String::new()
            }
        }
    } else {
        if config.post_processing_enabled
            && !config.post_processing_hotkey.is_empty()
            && config.post_processing_hotkey == config.hotkey
        {
            errors.push("post-processing hotkey must differ from the Live Mic hotkey".to_string());
        }
        String::new()
    };

    let configured_meeting = if !config.meeting_hotkey.is_empty()
        && config.meeting_hotkey != config.hotkey
        && (!post_requested || config.meeting_hotkey != config.post_processing_hotkey)
    {
        config.meeting_hotkey.as_str()
    } else {
        ""
    };
    let meeting_error = if configured_meeting.is_empty() && !config.meeting_hotkey.is_empty() {
        Some("meeting hotkey must differ from the Live Mic and post-processing hotkeys".to_string())
    } else if configured_meeting.is_empty() {
        None
    } else {
        match register(configured_meeting) {
            Ok(()) => None,
            Err(err) => Some(format!(
                "meeting hotkey '{configured_meeting}' is unavailable: {err}"
            )),
        }
    };

    let mut meeting_hotkey = if meeting_error.is_none() {
        configured_meeting.to_string()
    } else {
        String::new()
    };
    let mut meeting_fallback = false;
    if let Some(primary_error) = meeting_error {
        if MEETING_HOTKEY_FALLBACK != config.hotkey
            && (!post_requested || MEETING_HOTKEY_FALLBACK != config.post_processing_hotkey)
            && register(MEETING_HOTKEY_FALLBACK).is_ok()
        {
            meeting_hotkey = MEETING_HOTKEY_FALLBACK.to_string();
            meeting_fallback = true;
        } else {
            errors.push(format!(
                "{primary_error}; meeting fallback '{MEETING_HOTKEY_FALLBACK}' is also unavailable"
            ));
        }
    }

    OptionalHotkeyRegistration {
        post_processing_hotkey,
        meeting_hotkey,
        meeting_fallback,
        errors,
    }
}

fn fetch_backend_hotkey_config(access: &BackendAccess) -> Result<BackendHotkeyConfig, String> {
    let value = request_backend_json(access, "GET", "/api/settings")?;
    Ok(backend_hotkey_config_from_value(&value))
}

fn backend_hotkey_config_from_value(value: &Value) -> BackendHotkeyConfig {
    let raw_hotkey = value
        .get("hotkeyRaw")
        .or_else(|| value.get("hotkey"))
        .and_then(Value::as_str)
        .unwrap_or(DEFAULT_LIVE_MIC_HOTKEY);
    let raw_mode = value
        .get("mode")
        .and_then(Value::as_str)
        .unwrap_or("toggle");
    let raw_post_processing_hotkey = value
        .get("postProcessingHotkeyRaw")
        .or_else(|| value.get("postProcessingHotkey"))
        .and_then(Value::as_str)
        .unwrap_or(DEFAULT_POST_PROCESSING_HOTKEY);
    let post_processing_enabled = value
        .get("postProcessingEnabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let raw_meeting_hotkey = value
        .get("meetingHotkeyRaw")
        .or_else(|| value.get("meetingHotkey"))
        .and_then(Value::as_str)
        .unwrap_or(DEFAULT_MEETING_HOTKEY);

    BackendHotkeyConfig {
        remote_desktop_hotkeys: value
            .get("remoteDesktopHotkeys")
            .and_then(Value::as_bool)
            .unwrap_or(false),
        hotkey: normalize_global_shortcut(raw_hotkey),
        post_processing_hotkey: normalize_global_shortcut(raw_post_processing_hotkey),
        post_processing_enabled,
        meeting_hotkey: normalize_global_shortcut(raw_meeting_hotkey),
        mode: normalize_hotkey_mode(raw_mode),
    }
}

fn normalize_hotkey_mode(mode: &str) -> String {
    if mode.trim().eq_ignore_ascii_case("push_to_talk") {
        "push_to_talk".to_string()
    } else {
        "toggle".to_string()
    }
}

fn normalize_global_shortcut(hotkey: &str) -> String {
    hotkey
        .split('+')
        .map(str::trim)
        .filter(|part| !part.is_empty())
        .map(|part| part.to_ascii_lowercase())
        .collect::<Vec<_>>()
        .join("+")
}

fn post_backend_path_with_body(
    access: &BackendAccess,
    path: &str,
    body: Option<&Value>,
) -> Result<Value, String> {
    request_backend_json_with_body(access, "POST", path, body)
}

fn request_backend_shutdown(access: &BackendAccess) -> Result<(), String> {
    let (host, port) = parse_loopback_backend_url(&access.base_url)?;
    let addr = SocketAddr::from((host, port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(500))
        .map_err(|err| format!("could not connect for backend shutdown: {err}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(1)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(1)));
    let request = build_backend_http_request(
        "POST",
        "/api/runtime/shutdown",
        port,
        &access.session_token,
        "",
    );
    stream
        .write_all(request.as_bytes())
        .map_err(|err| format!("could not write backend shutdown request: {err}"))?;
    let response = read_backend_response_limited(&mut stream, BACKEND_HEALTH_MAX_RESPONSE_BYTES)?;
    let (status, _) = split_http_response(&response)?;
    if !status.starts_with("HTTP/1.1 2") && !status.starts_with("HTTP/1.0 2") {
        return Err(format!("backend shutdown returned {status}"));
    }
    Ok(())
}

fn request_backend_json(access: &BackendAccess, method: &str, path: &str) -> Result<Value, String> {
    request_backend_json_with_body(access, method, path, None)
}

fn request_backend_json_with_body(
    access: &BackendAccess,
    method: &str,
    path: &str,
    body: Option<&Value>,
) -> Result<Value, String> {
    let (host, port) = parse_loopback_backend_url(&access.base_url)?;
    let addr = SocketAddr::from((host, port));
    let mut stream = TcpStream::connect_timeout(&addr, Duration::from_millis(500))
        .map_err(|err| format!("could not connect to backend: {err}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));

    let body_text = body.map(Value::to_string).unwrap_or_default();
    let request = build_backend_http_request(method, path, port, &access.session_token, &body_text);
    stream
        .write_all(request.as_bytes())
        .map_err(|err| format!("could not write backend request: {err}"))?;
    let response = read_backend_response_limited(&mut stream, BACKEND_JSON_MAX_RESPONSE_BYTES)?;
    let (status, body) = split_http_response(&response)?;
    if !status.starts_with("HTTP/1.1 2") && !status.starts_with("HTTP/1.0 2") {
        return Err(format!("backend returned {status}"));
    }
    serde_json::from_str::<Value>(body)
        .map_err(|err| format!("backend returned invalid JSON: {err}"))
}

fn read_backend_response_limited<R: Read>(
    reader: R,
    max_response_bytes: u64,
) -> Result<String, String> {
    let limit = max_response_bytes.max(1);
    let mut response = String::new();
    reader
        .take(limit.saturating_add(1))
        .read_to_string(&mut response)
        .map_err(|err| format!("could not read backend response: {err}"))?;
    if response.len() as u64 > limit {
        return Err(format!("backend response exceeded {limit} bytes"));
    }
    Ok(response)
}

fn build_backend_http_request(
    method: &str,
    path: &str,
    port: u16,
    session_token: &str,
    body: &str,
) -> String {
    let token_header = if session_token.is_empty() {
        String::new()
    } else {
        format!("X-Scriber-Token: {session_token}\r\n")
    };
    let content_type_header = if body.is_empty() {
        String::new()
    } else {
        "Content-Type: application/json\r\n".to_string()
    };
    format!(
        "{method} {path} HTTP/1.1\r\nHost: {DEFAULT_HOST}:{port}\r\n{token_header}{content_type_header}Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
}

fn split_http_response(response: &str) -> Result<(&str, &str), String> {
    let Some((head, body)) = response.split_once("\r\n\r\n") else {
        return Err("backend returned malformed HTTP response".to_string());
    };
    let status = head.lines().next().unwrap_or_default();
    Ok((status, body))
}

fn parse_loopback_backend_url(base_url: &str) -> Result<([u8; 4], u16), String> {
    let trimmed = base_url.trim().trim_end_matches('/');
    let rest = trimmed
        .strip_prefix("http://")
        .ok_or_else(|| format!("unsupported backend URL: {base_url}"))?;
    let Some((host, port_raw)) = rest.rsplit_once(':') else {
        return Err(format!("backend URL has no port: {base_url}"));
    };
    if host != DEFAULT_HOST && host != "localhost" {
        return Err(format!("backend URL is not loopback: {base_url}"));
    }
    let port = port_raw
        .parse::<u16>()
        .map_err(|err| format!("backend URL has invalid port: {err}"))?;
    Ok(([127, 0, 0, 1], port))
}

struct BackendCommandSpec {
    program: PathBuf,
    args: Vec<String>,
    working_dir: PathBuf,
    launch_kind: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct PythonRuntimePolicy {
    schema_version: u8,
    name: String,
    python: PythonRuntimeIdentity,
    runtime_flavor: String,
    variant_id: String,
    compiler: String,
    tail_call_interpreter: bool,
    jit: PythonJitPolicy,
    runtime_lock_sha256: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct PythonRuntimeIdentity {
    version: String,
    cache_tag: String,
    dll: PythonRuntimeDllIdentity,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct PythonRuntimeDllIdentity {
    path: String,
    length: u64,
    sha256: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct PythonJitPolicy {
    available: bool,
    expected: bool,
    active: bool,
}

#[derive(Debug, PartialEq, Eq)]
struct PythonRuntimeChildEnvironment {
    jit: &'static str,
    manifest_path: Option<PathBuf>,
    runtime_lock_sha256: Option<String>,
}

fn is_lower_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn python_runtime_environment(
    spec: &BackendCommandSpec,
) -> Result<PythonRuntimeChildEnvironment, String> {
    if spec.launch_kind != "sidecar" {
        return Ok(PythonRuntimeChildEnvironment {
            jit: "0",
            manifest_path: None,
            runtime_lock_sha256: None,
        });
    }

    let manifest_path = spec.working_dir.join(PYTHON_RUNTIME_POLICY_MANIFEST);
    let bytes = fs::read(&manifest_path)
        .map_err(|_| "Packaged Python runtime policy is missing.".to_string())?;
    if bytes.len() > 64 * 1024 {
        return Err("Packaged Python runtime policy is too large.".to_string());
    }
    let raw = std::str::from_utf8(&bytes)
        .map_err(|_| "Packaged Python runtime policy is not UTF-8.".to_string())?
        .trim_start_matches('\u{feff}');
    let policy: PythonRuntimePolicy = serde_json::from_str(raw)
        .map_err(|_| "Packaged Python runtime policy is invalid.".to_string())?;
    if policy.schema_version != 1 || policy.name != "scriber-python-runtime-policy" {
        return Err("Packaged Python runtime policy contract is unsupported.".to_string());
    }
    if policy.python.version != "3.14.9" || policy.python.cache_tag != "cpython-314" {
        return Err("Packaged Python runtime must be exactly CPython 3.14.9.".to_string());
    }
    let expected_tail = policy.runtime_flavor == "ClangPgoTail";
    if !matches!(
        policy.runtime_flavor.as_str(),
        "Official" | "ClangPgo" | "ClangPgoTail"
    ) || policy.tail_call_interpreter != expected_tail
    {
        return Err("Packaged Python runtime flavor is invalid.".to_string());
    }
    let compiler = policy.compiler.to_ascii_lowercase();
    if (policy.runtime_flavor == "Official" && !compiler.contains("msc"))
        || (policy.runtime_flavor != "Official" && !compiler.contains("clang"))
    {
        return Err("Packaged Python compiler does not match its runtime flavor.".to_string());
    }
    if policy.jit.expected != policy.jit.active || (policy.jit.expected && !policy.jit.available) {
        return Err("Packaged Python JIT policy is internally inconsistent.".to_string());
    }
    let expected_variant = match (policy.runtime_flavor.as_str(), policy.jit.expected) {
        ("Official", false) => "O0",
        ("Official", true) => "O1",
        ("ClangPgo", false) => "C0",
        ("ClangPgo", true) => "C1",
        ("ClangPgoTail", false) => "T0",
        ("ClangPgoTail", true) => "T1",
        _ => "",
    };
    if policy.variant_id != expected_variant {
        return Err("Packaged Python runtime variant is invalid.".to_string());
    }
    if policy.python.dll.path != "_internal/python314.dll"
        || policy.python.dll.length == 0
        || !is_lower_sha256(&policy.python.dll.sha256)
        || !is_lower_sha256(&policy.runtime_lock_sha256)
    {
        return Err("Packaged Python runtime identity is invalid.".to_string());
    }
    let dll_path = spec.working_dir.join("_internal").join("python314.dll");
    let dll_length = fs::metadata(&dll_path)
        .map_err(|_| "Packaged python314.dll is missing.".to_string())?
        .len();
    if dll_length != policy.python.dll.length {
        return Err("Packaged python314.dll length does not match its policy.".to_string());
    }

    Ok(PythonRuntimeChildEnvironment {
        jit: if policy.jit.expected { "1" } else { "0" },
        manifest_path: Some(manifest_path),
        runtime_lock_sha256: Some(policy.runtime_lock_sha256),
    })
}

fn spawn_backend(
    port: u16,
    resource_dir: Option<&Path>,
    app_version: &str,
    session_token: &str,
    shell_ipc_config: Option<&shell_ipc::ShellIpcConfig>,
) -> Result<(Child, String), String> {
    let spec = resolve_backend_command(resource_dir)?;
    let python_runtime = python_runtime_environment(&spec)?;
    let data_dir = scriber_data_dir();
    fs::create_dir_all(&data_dir)
        .map_err(|err| format!("Could not create Scriber data directory: {err}"))?;
    write_shell_log_to_dir(
        &data_dir,
        &backend_starting_log_message(&spec.launch_kind, &spec.program, port, &data_dir),
    );
    let log_path = data_dir.join("logs").join("tauri-backend.log");
    let mut command = Command::new(&spec.program);
    command
        .args(&spec.args)
        .current_dir(&spec.working_dir)
        .env("SCRIBER_WEB_HOST", DEFAULT_HOST)
        .env("SCRIBER_WEB_PORT", port.to_string())
        .env("SCRIBER_VERSION", app_version)
        .env("SCRIBER_RUNTIME_MODE", "tauri-supervised")
        .env("SCRIBER_BACKEND_LAUNCH_KIND", &spec.launch_kind)
        .env(SESSION_TOKEN_ENV, session_token)
        .env(DISABLE_HOTKEYS_ENV, "1")
        .env("SCRIBER_LOG_STDERR", "1")
        .env(
            diagnostic_logging::ENABLED_ENV,
            if diagnostic_logging::enabled() {
                "1"
            } else {
                "0"
            },
        )
        .env("SCRIBER_DATA_DIR", &data_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // Keep managed desktop backend idle memory lean by opting out of eager
    // startup ML/STT imports unless the user or harness explicitly set them.
    if env::var_os("SCRIBER_PREWARM_MODELS_ON_STARTUP").is_none() {
        command.env("SCRIBER_PREWARM_MODELS_ON_STARTUP", "0");
    }
    if env::var_os("SCRIBER_PREWARM_STT_ON_STARTUP").is_none() {
        command.env("SCRIBER_PREWARM_STT_ON_STARTUP", "0");
    }
    for name in [
        PYTHON_JIT_ENV,
        PYTHON_GIL_ENV,
        PYTHON_TLBC_ENV,
        PYTHON_RUNTIME_POLICY_ENV,
        PYTHON_RUNTIME_LOCK_SHA256_ENV,
    ] {
        command.env_remove(name);
    }
    command.env(PYTHON_JIT_ENV, python_runtime.jit);
    if let Some(path) = python_runtime.manifest_path.as_ref() {
        command.env(PYTHON_RUNTIME_POLICY_ENV, path);
    }
    if let Some(sha256) = python_runtime.runtime_lock_sha256.as_ref() {
        command.env(PYTHON_RUNTIME_LOCK_SHA256_ENV, sha256);
    }
    // Official builds carry the public Entra application ID in the desktop
    // binary. Development builds may inherit a valid process override. Remove
    // the inherited value first so an invalid value never reaches the worker.
    command.env_remove(outlook_config::CLIENT_ID_ENV);
    if let Some(client_id) = outlook_config::configured_client_id() {
        command.env(outlook_config::CLIENT_ID_ENV, client_id);
    }
    // The B7 provider replay control plane is available only to an installed
    // release sidecar. Remove the inherited value first so debug/source
    // launches and malformed UUIDs cannot accidentally enable backend routes.
    command.env_remove(B7_PROVIDER_REPLAY_RUN_ID_ENV);
    if let Some(run_id) = provider_replay_run_id_for_child(
        &env::var(B7_PROVIDER_REPLAY_RUN_ID_ENV).unwrap_or_default(),
        !cfg!(debug_assertions),
        &spec.launch_kind,
    ) {
        command.env(B7_PROVIDER_REPLAY_RUN_ID_ENV, run_id);
    }
    for (name, value) in shell_ipc_env_pairs(shell_ipc_config) {
        command.env(name, value);
    }
    hide_child_console_window(&mut command);
    match command.spawn() {
        Ok(mut child) => {
            let output_forwarders = (|| -> std::io::Result<()> {
                if let Some(stdout) = child.stdout.take() {
                    diagnostic_logging::forward_backend_output(stdout, log_path.clone())?;
                }
                if let Some(stderr) = child.stderr.take() {
                    diagnostic_logging::forward_backend_output(stderr, log_path.clone())?;
                }
                Ok(())
            })();
            if output_forwarders.is_err() {
                let _ = child.kill();
                let _ = child.wait();
                return Err("Could not start managed-backend output handling.".to_string());
            }
            write_shell_log_to_dir(
                &data_dir,
                &backend_started_log_message(child.id(), &spec.launch_kind),
            );
            Ok((child, spec.launch_kind))
        }
        Err(err) => {
            let message = backend_spawn_failed_message(&spec.program, &err);
            write_shell_log_to_dir(&data_dir, &message);
            Err(message)
        }
    }
}

fn resolve_backend_command(resource_dir: Option<&Path>) -> Result<BackendCommandSpec, String> {
    if let Some(program) = find_backend_executable(resource_dir)? {
        let working_dir = program
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
        return Ok(BackendCommandSpec {
            program,
            args: Vec::new(),
            working_dir,
            launch_kind: "sidecar".to_string(),
        });
    }

    let repo_root =
        find_repo_root().ok_or_else(|| "Could not locate Scriber repository root".to_string())?;
    Ok(BackendCommandSpec {
        program: find_python(&repo_root),
        args: vec!["-m".to_string(), "src.web_api".to_string()],
        working_dir: repo_root,
        launch_kind: "python-module".to_string(),
    })
}

fn find_backend_executable(resource_dir: Option<&Path>) -> Result<Option<PathBuf>, String> {
    if let Ok(raw) = env::var("SCRIBER_BACKEND_EXE") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            let path = absolute_path(trimmed);
            if !is_allowed_backend_executable_name(&path) {
                return Err(format!(
                    "SCRIBER_BACKEND_EXE must point to a Scriber backend sidecar executable named one of: {}",
                    backend_executable_names().join(", ")
                ));
            }
            if path.is_file() {
                return Ok(Some(path));
            }
            return Err(format!(
                "SCRIBER_BACKEND_EXE does not exist (path_hash={})",
                diagnostic_path_hash(&path)
            ));
        }
    }

    Ok(find_backend_executable_in_dirs(
        &backend_executable_dirs(resource_dir),
        backend_executable_names(),
    ))
}

fn find_backend_executable_in_dirs(dirs: &[PathBuf], names: &[&str]) -> Option<PathBuf> {
    for dir in dirs {
        for name in names {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

fn is_allowed_backend_executable_name(path: &Path) -> bool {
    let Some(file_name) = path.file_name().and_then(|name| name.to_str()) else {
        return false;
    };
    backend_executable_names()
        .iter()
        .any(|allowed| file_name.eq_ignore_ascii_case(allowed))
}

fn backend_executable_dirs(resource_dir: Option<&Path>) -> Vec<PathBuf> {
    let mut dirs: Vec<PathBuf> = Vec::new();
    if let Ok(raw) = env::var("SCRIBER_BACKEND_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            push_unique_dir(&mut dirs, absolute_path(trimmed));
        }
    }
    if let Ok(exe) = env::current_exe() {
        if let Some(exe_dir) = exe.parent() {
            push_unique_dir(&mut dirs, exe_dir.to_path_buf());
            push_unique_dir(&mut dirs, exe_dir.join("backend"));
            push_unique_dir(&mut dirs, exe_dir.join("binaries"));
        }
    }
    if let Some(resource_dir) = resource_dir {
        push_unique_dir(&mut dirs, resource_dir.to_path_buf());
        push_unique_dir(&mut dirs, resource_dir.join("backend"));
        push_unique_dir(&mut dirs, resource_dir.join("binaries"));
    }
    dirs
}

fn push_unique_dir(dirs: &mut Vec<PathBuf>, dir: PathBuf) {
    if !dirs.iter().any(|existing| existing == &dir) {
        dirs.push(dir);
    }
}

#[cfg(windows)]
fn backend_executable_names() -> &'static [&'static str] {
    &[
        "scriber-backend.exe",
        "scriber-backend-x86_64-pc-windows-msvc.exe",
    ]
}

#[cfg(not(windows))]
fn backend_executable_names() -> &'static [&'static str] {
    &[
        "scriber-backend",
        "scriber-backend-x86_64-unknown-linux-gnu",
        "scriber-backend-aarch64-apple-darwin",
        "scriber-backend-x86_64-apple-darwin",
    ]
}

fn scriber_data_dir() -> PathBuf {
    if let Ok(raw) = env::var("SCRIBER_DATA_DIR") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return absolute_path(trimmed);
        }
    }

    #[cfg(windows)]
    {
        if let Ok(local_app_data) = env::var("LOCALAPPDATA") {
            let trimmed = local_app_data.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed).join("Scriber");
            }
        }
        if let Ok(app_data) = env::var("APPDATA") {
            let trimmed = app_data.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed).join("Scriber");
            }
        }
    }

    #[cfg(not(windows))]
    {
        if let Ok(xdg_data_home) = env::var("XDG_DATA_HOME") {
            let trimmed = xdg_data_home.trim();
            if !trimmed.is_empty() {
                return PathBuf::from(trimmed).join("scriber");
            }
        }
        if let Ok(home) = env::var("HOME") {
            let trimmed = home.trim();
            if !trimmed.is_empty() {
                #[cfg(target_os = "macos")]
                {
                    return PathBuf::from(trimmed)
                        .join("Library")
                        .join("Application Support")
                        .join("Scriber");
                }
                #[cfg(not(target_os = "macos"))]
                {
                    return PathBuf::from(trimmed)
                        .join(".local")
                        .join("share")
                        .join("scriber");
                }
            }
        }
    }

    env::current_dir()
        .unwrap_or_else(|_| PathBuf::from("."))
        .join("scriber-data")
}

fn timestamp_millis() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis())
        .unwrap_or(0)
}

fn diagnostic_path_hash(path: &Path) -> String {
    redaction::hash_sensitive_identifier(&path.to_string_lossy())
}

fn diagnostic_process_id_hash(pid: u32) -> String {
    redaction::hash_sensitive_identifier(&pid.to_string())
}

fn diagnostic_program_label(program: &Path) -> String {
    program
        .file_name()
        .and_then(|value| value.to_str())
        .filter(|value| !value.is_empty())
        .unwrap_or("backend")
        .to_string()
}

fn backend_starting_log_message(
    launch_kind: &str,
    program: &Path,
    port: u16,
    data_dir: &Path,
) -> String {
    format!(
        "starting backend launch_kind={} program_label={} program_path_hash={} port={} data_dir_hash={}",
        launch_kind,
        diagnostic_program_label(program),
        diagnostic_path_hash(program),
        port,
        diagnostic_path_hash(data_dir),
    )
}

fn backend_started_log_message(pid: u32, launch_kind: &str) -> String {
    format!(
        "backend started pid_hash={} launch_kind={} backend_log_label=tauri-backend.log",
        diagnostic_process_id_hash(pid),
        launch_kind,
    )
}

fn backend_spawn_failed_message(program: &Path, error: &std::io::Error) -> String {
    format!(
        "backend spawn failed program_label={} program_path_hash={} error={error}",
        diagnostic_program_label(program),
        diagnostic_path_hash(program),
    )
}

fn write_shell_log(message: &str) {
    let data_dir = scriber_data_dir();
    write_shell_log_to_dir(&data_dir, message);
}

fn write_shell_log_to_dir(data_dir: &Path, message: &str) {
    diagnostic_logging::append(
        &data_dir.join("logs").join("tauri-shell.log"),
        format!("{} {}\n", timestamp_millis(), message).as_bytes(),
    );
}

fn write_backend_exit_metadata(pid: u32, launch_kind: &str, status: &str) {
    let data_dir = scriber_data_dir();
    let log_dir = data_dir.join("logs");
    let payload = backend_exit_metadata_payload(pid, launch_kind, status);
    diagnostic_logging::append(
        &log_dir.join("backend-crash-metadata.jsonl"),
        format!("{payload}\n").as_bytes(),
    );
    write_shell_log_to_dir(
        &data_dir,
        &format!(
            "managed backend exited pid_hash={} launch_kind={launch_kind} status={status}",
            diagnostic_process_id_hash(pid),
        ),
    );
}

fn backend_exit_metadata_payload(pid: u32, launch_kind: &str, status: &str) -> Value {
    json!({
        "timestampMs": timestamp_millis(),
        "event": "managed_backend_exit",
        "pidHash": diagnostic_process_id_hash(pid),
        "launchKind": launch_kind,
        "status": status,
    })
}

fn absolute_path(raw: &str) -> PathBuf {
    let path = PathBuf::from(raw);
    if path.is_absolute() {
        path
    } else {
        env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(path)
    }
}

#[cfg(windows)]
fn attach_child_to_kill_job(child: &Child) -> (Option<BackendJob>, Option<String>) {
    use std::os::windows::io::AsRawHandle;

    unsafe {
        let job = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if job.is_null() {
            return (
                None,
                Some(format!(
                    "backend kill job unavailable: {}",
                    std::io::Error::last_os_error()
                )),
            );
        }

        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let set_ok = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const _,
            std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if set_ok == 0 {
            let err = std::io::Error::last_os_error();
            let _ = CloseHandle(job);
            return (None, Some(format!("backend kill job setup failed: {err}")));
        }

        let process_handle = child.as_raw_handle() as HANDLE;
        if AssignProcessToJobObject(job, process_handle) == 0 {
            let err = std::io::Error::last_os_error();
            let _ = CloseHandle(job);
            return (
                None,
                Some(format!("backend kill job assignment failed: {err}")),
            );
        }

        (Some(BackendJob { handle: job }), None)
    }
}

#[cfg(not(windows))]
fn attach_child_to_kill_job(_child: &Child) -> (Option<BackendJob>, Option<String>) {
    (None, None)
}

#[cfg(windows)]
fn hide_child_console_window(command: &mut Command) {
    use std::os::windows::process::CommandExt;

    command.creation_flags(CREATE_NO_WINDOW);
}

#[cfg(not(windows))]
fn hide_child_console_window(_command: &mut Command) {}

fn find_python(repo_root: &Path) -> PathBuf {
    if let Ok(raw) = env::var("SCRIBER_PYTHON") {
        let trimmed = raw.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    let candidates = [
        repo_root.join("venv").join("Scripts").join("python.exe"),
        repo_root.join(".venv").join("Scripts").join("python.exe"),
        repo_root.join("venv").join("bin").join("python"),
        repo_root.join(".venv").join("bin").join("python"),
    ];
    candidates
        .into_iter()
        .find(|candidate| candidate.exists())
        .unwrap_or_else(|| PathBuf::from("python"))
}

fn find_repo_root() -> Option<PathBuf> {
    if let Ok(raw) = env::var("SCRIBER_REPO_ROOT") {
        let path = PathBuf::from(raw);
        if path.join("src").join("web_api.py").exists() {
            return Some(path);
        }
    }

    let current = env::current_dir().ok()?;
    let mut candidates = vec![current.clone()];
    candidates.extend(current.ancestors().map(Path::to_path_buf));
    for candidate in candidates {
        if candidate.join("src").join("web_api.py").exists() {
            return Some(candidate);
        }
        let parent_candidate = candidate
            .parent()
            .and_then(Path::parent)
            .map(Path::to_path_buf);
        if let Some(root) = parent_candidate {
            if root.join("src").join("web_api.py").exists() {
                return Some(root);
            }
        }
    }
    None
}

fn allocate_loopback_port() -> Option<u16> {
    TcpListener::bind((DEFAULT_HOST, 0))
        .ok()
        .and_then(|listener| listener.local_addr().ok().map(|addr| addr.port()))
}

fn port_appears_free(port: u16) -> bool {
    TcpListener::bind((DEFAULT_HOST, port)).is_ok()
}

fn base_url(port: u16) -> String {
    format!("http://{DEFAULT_HOST}:{port}")
}

fn backend_ready_for_snapshot(
    health_ready: bool,
    authenticated: bool,
    child_present: bool,
    force_managed: bool,
) -> bool {
    health_ready && (child_present || (!force_managed && authenticated))
}

fn backend_snapshot_identity_matches(
    snapshot_port: u16,
    current_port: u16,
    snapshot_child_pid: Option<u32>,
    current_child_pid: Option<u32>,
) -> bool {
    snapshot_port == current_port && snapshot_child_pid == current_child_pid
}

fn authenticated_backend_ready(access: &BackendAccess) -> bool {
    let Ok((host, port)) = parse_loopback_backend_url(&access.base_url) else {
        return false;
    };
    let addr = SocketAddr::from((host, port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(250)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(750)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(750)));
    let request =
        build_backend_http_request("GET", "/api/runtime", port, &access.session_token, "");
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let Ok(response) =
        read_backend_response_limited(&mut stream, BACKEND_HEALTH_MAX_RESPONSE_BYTES)
    else {
        return false;
    };
    let Ok((status, body)) = split_http_response(&response) else {
        return false;
    };
    if !status.starts_with("HTTP/1.1 2") && !status.starts_with("HTTP/1.0 2") {
        return false;
    }
    serde_json::from_str::<Value>(body)
        .map(|value| runtime_identity_ready(&value))
        .unwrap_or(false)
}

fn runtime_identity_ready(value: &Value) -> bool {
    value.get("apiVersion").is_some() && value.get("runtimeMode").is_some()
}

fn health_ready(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(250)) else {
        return false;
    };
    let _ = stream.set_read_timeout(Some(Duration::from_millis(750)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(750)));
    let request = format!(
        "GET /api/health HTTP/1.1\r\nHost: {DEFAULT_HOST}:{port}\r\nConnection: close\r\n\r\n"
    );
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut response = String::new();
    if stream
        .take(BACKEND_HEALTH_MAX_RESPONSE_BYTES)
        .read_to_string(&mut response)
        .is_err()
    {
        return false;
    }
    health_response_ready(&response)
}

fn health_response_ready(response: &str) -> bool {
    if !response.starts_with("HTTP/1.1 200") && !response.starts_with("HTTP/1.0 200") {
        return false;
    }
    let Some((_, body)) = response.split_once("\r\n\r\n") else {
        return false;
    };
    let Ok(value) = serde_json::from_str::<Value>(body) else {
        return false;
    };
    value.get("ok").and_then(Value::as_bool).unwrap_or(false)
        && value.get("apiVersion").is_some()
        && value.get("runtimeMode").is_some()
}

#[cfg(test)]
mod tests {
    use super::{
        acquire_single_instance_guard, autostart_command_for_exe, autostart_commands_match,
        backend_executable_names, backend_exit_metadata_payload, backend_spawn_failed_message,
        backend_start_timeout, backend_started_log_message, backend_starting_log_message,
        build_backend_http_request, desktop_autostart_default_enabled, desktop_window_icon_image,
        diagnostic_path_hash, diagnostic_process_id_hash, env_duration_ms, env_flag_enabled,
        find_backend_executable, find_backend_executable_in_dirs, health_response_ready,
        is_safe_transcript_id, is_shell_menu_item, managed_backend_start_timed_out,
        normalize_benchmark_uuid, normalize_global_shortcut, normalize_hotkey_mode,
        parse_desktop_autostart_user_choice, parse_loopback_backend_url,
        parse_shell_menu_smoke_actions, parse_youtube_deep_link, provider_replay_run_id_for_child,
        python_runtime_environment, read_backend_response_limited,
        recent_transcript_ids_from_value, request_backend_shutdown, resolve_session_token,
        shell_ipc, shell_ipc_env_pairs, shortcut_id_for_hotkey,
        should_attach_benchmark_hotkey_marker, should_hide_window_instead_of_closing,
        should_refresh_hotkey_after_backend_ready, should_show_initializing_overlay_for_hotkey,
        should_show_window_for_tray_click, should_wait_for_hotkey_backend, split_http_response,
        tray_icon_image, tray_icon_kind, tray_icon_size_for_scale_factor, tray_tooltip,
        wait_for_child_exit, youtube_deep_link_request_from_args, youtube_import_navigation_path,
        BackendAccess, BackendCommandSpec, BackendManager, BackendStatus,
        BackendStatusChangeTracker, DesktopHotkeyState, NativeDeviceObserveOnlyLogState,
        ShellMenuSmokeAction, TrayIconKind, TrayState, TrayStatus, TrayStatusInner, UiLocale,
        YoutubeDeepLinkRequest, AUTOSTART_DEFAULT_ENV, BACKEND_START_TIMEOUT,
        BACKEND_START_TIMEOUT_ENV, DEFAULT_HOST, HOTKEY_DISPATCH_DEBOUNCE,
        MENU_ITEM_COPY_TRANSCRIPT_PREFIX, MENU_ITEM_QUIT, MENU_ITEM_REFRESH_RECENT,
        MENU_ITEM_RESTART_BACKEND, MENU_ITEM_SHOW_WINDOW,
        NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS, NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL,
        SESSION_TOKEN_ENV, SHELL_IPC_API_VERSION_ENV, SHELL_IPC_PIPE_ENV, SHELL_IPC_TOKEN_ENV,
        TRAY_RECENT_TRANSCRIPT_LIMIT,
    };
    #[cfg(windows)]
    use super::{
        ico_resource_bits_for_size, native_windows_window_icons, WINDOWS_TASKBAR_ICON_SIZE,
        WINDOWS_TITLEBAR_ICON_SIZE,
    };
    use std::{
        env, fs,
        io::{Read, Write},
        net::TcpListener,
        path::PathBuf,
        thread,
        time::{Duration, Instant, SystemTime, UNIX_EPOCH},
    };
    use tauri::tray::{MouseButton, MouseButtonState};
    use tauri_plugin_global_shortcut::ShortcutState;

    #[test]
    fn tls_startup_supports_blocking_and_async_clients_on_worker_threads() {
        super::initialize_tls_crypto_provider();
        let provider = rustls::crypto::CryptoProvider::get_default()
            .expect("TLS provider installed before worker startup")
            .clone();
        super::initialize_tls_crypto_provider();
        assert!(std::sync::Arc::ptr_eq(
            &provider,
            rustls::crypto::CryptoProvider::get_default().expect("TLS provider remains installed")
        ));

        thread::spawn(|| {
            let _blocking_client = reqwest::blocking::Client::builder()
                .build()
                .expect("Outlook blocking client initializes without a crypto-provider panic");
            let _async_client = reqwest::Client::builder()
                .build()
                .expect("Updater async client initializes without a crypto-provider panic");
        })
        .join()
        .expect("HTTP client initialization worker must not panic");
    }

    #[test]
    fn backend_launch_waits_for_setup_without_probing_or_spawning() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind isolated probe port");
        listener
            .set_nonblocking(true)
            .expect("nonblocking listener");
        let port = listener.local_addr().expect("listener address").port();
        let manager = BackendManager::new(None);
        {
            let mut state = super::lock_unpoisoned(&manager.state);
            state.port = port;
            state.base_url = super::base_url(port);
        }

        assert!(!manager.is_configured());
        for status in [manager.ensure_started(), manager.status()] {
            assert!(!status.ready);
            assert!(!status.running);
            assert!(!status.managed);
            assert!(status.message.contains("waiting for desktop setup"));
        }
        assert!(manager.restart().is_err());
        {
            let mut state = super::lock_unpoisoned(&manager.state);
            let status = super::start_managed_backend(&mut state, 1, "must stay deferred");
            assert!(!status.running);
            assert_eq!(state.port, port);
            assert_eq!(state.base_url, super::base_url(port));
            assert!(state.child.is_none());
            assert!(state.job.is_none());
            assert!(state.started_at.is_none());
            assert!(state.unhealthy_since.is_none());
        }
        assert!(matches!(
            listener.accept(),
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock
        ));
    }

    #[test]
    fn backend_launch_configuration_binds_package_version_and_resources_once() {
        let manager = BackendManager::new(None);
        let resource_dir = PathBuf::from("installed-resources");
        manager
            .configure_launch("9.8.7".to_string(), Some(resource_dir.clone()))
            .expect("configure from Tauri package information");
        assert!(manager.is_configured());
        assert!(manager.configure_launch("0.1.0".to_string(), None).is_err());
        let state = super::lock_unpoisoned(&manager.state);
        let config = state
            .launch_config
            .as_ref()
            .expect("complete launch inputs");
        assert_eq!(config.app_version, "9.8.7");
        assert_eq!(config.resource_dir.as_ref(), Some(&resource_dir));
        assert!(state.child.is_none());
    }

    #[test]
    fn blocking_backend_and_hotkey_commands_never_run_on_the_main_ui_thread() {
        // Synchronous `#[tauri::command]` handlers execute on the main UI
        // thread. These commands probe health, stop/wait for processes, drain
        // audio sidecars, call backend HTTP, or re-register shortcuts.
        // Normalize a CRLF Windows checkout before matching declarations.
        let source = include_str!("lib.rs").replace("\r\n", "\n");
        for name in [
            "ensure_backend_running",
            "backend_status",
            "restart_backend",
            "refresh_global_hotkey",
            "set_global_hotkey_capture_active",
            "get_backend_access",
        ] {
            let async_declaration = format!("#[tauri::command]\nasync fn {name}(");
            let sync_declaration = format!("#[tauri::command]\nfn {name}(");
            assert!(
                source.contains(&async_declaration),
                "{name} must be an async Tauri command"
            );
            assert!(
                !source.contains(&sync_declaration),
                "{name} must not be a synchronous main-thread Tauri command"
            );
            let body = source
                .split(&async_declaration)
                .nth(1)
                .and_then(|rest| rest.split("\n}\n").next())
                .expect("command body");
            assert!(
                body.contains("run_blocking_desktop_command("),
                "{name} must delegate its blocking work to the blocking pool"
            );
        }
        let tray_action = source
            .split("#[tauri::command]\nasync fn tray_action(")
            .nth(1)
            .and_then(|rest| rest.split("\n}\n").next())
            .expect("tray action body");
        assert!(tray_action.contains("tray_action_blocks_on_backend(&action)"));
        assert!(super::tray_action_blocks_on_backend("restart_backend"));
        assert!(super::tray_action_blocks_on_backend(" toggle_live "));
        assert!(super::tray_action_blocks_on_backend("start_live"));
        assert!(!super::tray_action_blocks_on_backend("hide"));
    }

    fn spawn_idle_test_child() -> std::process::Child {
        #[cfg(windows)]
        let mut command = {
            let mut command = std::process::Command::new("ping");
            command.args(["-n", "30", "127.0.0.1"]);
            command
        };
        #[cfg(not(windows))]
        let mut command = {
            let mut command = std::process::Command::new("sleep");
            command.arg("30");
            command
        };
        command
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("spawn idle stand-in for a managed backend")
    }

    struct GatedTerminator {
        terminator: super::BackendTerminator,
        entered: std::sync::mpsc::Receiver<()>,
        release: std::sync::mpsc::Sender<()>,
        calls: std::sync::Arc<std::sync::atomic::AtomicUsize>,
    }

    fn gated_terminator() -> GatedTerminator {
        let (entered_tx, entered_rx) = std::sync::mpsc::channel::<()>();
        let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
        let entered_tx = std::sync::Mutex::new(entered_tx);
        let release_rx = std::sync::Mutex::new(release_rx);
        let calls = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let observed_calls = calls.clone();
        let terminator: super::BackendTerminator =
            std::sync::Arc::new(move |termination: super::ManagedBackendTermination| {
                observed_calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                let _ = super::lock_unpoisoned(&entered_tx).send(());
                // Disconnection (gate dropped) releases immediately, e.g. for
                // the manager's own Drop at test teardown.
                let _ = super::lock_unpoisoned(&release_rx).recv_timeout(Duration::from_secs(20));
                if let Some(mut child) = termination.child {
                    let _ = child.kill();
                    let _ = child.wait();
                }
            });
        GatedTerminator {
            terminator,
            entered: entered_rx,
            release: release_tx,
            calls,
        }
    }

    fn assert_prompt<T>(label: &str, work: impl FnOnce() -> T) -> T {
        let started = Instant::now();
        let value = work();
        let elapsed = started.elapsed();
        assert!(
            elapsed < Duration::from_millis(500),
            "{label} blocked for {elapsed:?} during backend termination"
        );
        value
    }

    #[test]
    fn backend_termination_runs_outside_the_state_lock_without_duplicate_spawn() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("bind isolated probe port");
        listener
            .set_nonblocking(true)
            .expect("nonblocking listener");
        let port = listener.local_addr().expect("listener address").port();
        let gate = gated_terminator();
        let manager = std::sync::Arc::new(BackendManager::with_terminator(
            None,
            gate.terminator.clone(),
        ));
        manager
            .configure_launch("0.0.0-test".to_string(), None)
            .expect("configure launch");
        let child = spawn_idle_test_child();
        {
            let mut state = super::lock_unpoisoned(&manager.state);
            state.port = port;
            state.base_url = super::base_url(port);
            state.child = Some(child);
            state.started_at = None;
            state.launch_kind = "test".to_string();
        }

        let terminating_manager = manager.clone();
        let termination = thread::spawn(move || {
            let state = super::lock_unpoisoned(&terminating_manager.state);
            let state = terminating_manager
                .stop_managed_child_outside_lock(state, "Managed backend is restarting");
            (
                state.terminating,
                state.child.is_none(),
                state.started_at.is_none(),
                state.launch_kind.clone(),
            )
        });
        gate.entered
            .recv_timeout(Duration::from_secs(10))
            .expect("termination entered its blocking phase");

        let access = assert_prompt("access()", || manager.access());
        assert_eq!(access.base_url, super::base_url(port));
        let snapshot = assert_prompt("status_from_state", || {
            let state = super::lock_unpoisoned(&manager.state);
            assert!(state.terminating.is_some());
            assert!(state.child.is_none(), "child is detached for termination");
            super::status_from_state(&state, true)
        });
        let concurrent = [
            assert_prompt("status()", || manager.status()),
            assert_prompt("ensure_started()", || manager.ensure_started()),
            assert_prompt("restart()", || {
                manager.restart().expect("coalesced restart")
            }),
            snapshot,
        ];
        for status in concurrent {
            assert!(!status.ready, "a terminating backend is never ready");
            assert!(status.running);
            assert!(status.starting, "callers must wait for the replacement");
            assert!(status.managed);
            assert_eq!(status.pid, None);
            assert!(status.message.contains("restarting"));
            assert_eq!(status.launch_kind, "test");
        }
        {
            let state = super::lock_unpoisoned(&manager.state);
            assert!(state.child.is_none(), "no duplicate backend was spawned");
            assert_eq!(state.port, port);
        }
        assert!(
            matches!(
                listener.accept(),
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock
            ),
            "the detached process must not be probed or attached as external"
        );
        assert_eq!(gate.calls.load(std::sync::atomic::Ordering::SeqCst), 1);

        gate.release.send(()).expect("release termination");
        let (terminating, child_cleared, started_cleared, launch_kind) =
            termination.join().expect("termination thread");
        assert_eq!(terminating, None);
        assert!(child_cleared);
        assert!(started_cleared);
        assert_eq!(launch_kind, "none");
        assert_eq!(gate.calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        let after = {
            let state = super::lock_unpoisoned(&manager.state);
            super::status_from_state(&state, false)
        };
        assert!(!after.running && !after.starting && !after.managed);
        drop(gate);
    }

    #[test]
    fn backend_termination_marker_is_cleared_when_the_blocking_phase_panics() {
        let panicked = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let observed = panicked.clone();
        let terminator: super::BackendTerminator =
            std::sync::Arc::new(move |termination: super::ManagedBackendTermination| {
                drop(termination);
                if !observed.swap(true, std::sync::atomic::Ordering::SeqCst) {
                    panic!("injected backend termination failure");
                }
            });
        let manager = BackendManager::with_terminator(None, terminator);
        manager
            .configure_launch("0.0.0-test".to_string(), None)
            .expect("configure launch");

        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let state = super::lock_unpoisoned(&manager.state);
            drop(manager.stop_managed_child_outside_lock(state, "Managed backend is restarting"));
        }));
        assert!(result.is_err(), "the injected failure propagates");
        assert!(panicked.load(std::sync::atomic::Ordering::SeqCst));

        let state = super::lock_unpoisoned(&manager.state);
        assert_eq!(state.terminating, None, "termination marker must not stick");
        assert!(state.started_at.is_none());
        assert_eq!(state.launch_kind, "none");
        let status = super::status_from_state(&state, false);
        assert!(!status.starting && !status.managed && !status.running);
    }

    #[test]
    fn stale_termination_generation_cannot_clear_a_newer_termination() {
        // A no-op terminator keeps this test's teardown from running the real
        // global audio drain, which would invalidate parallel audio-start tests.
        let manager = BackendManager::with_terminator(None, std::sync::Arc::new(|_| {}));
        let mut state = super::lock_unpoisoned(&manager.state);
        let (_first, first_generation) =
            super::begin_managed_termination(&mut state, "Managed backend is restarting");
        super::finish_managed_termination(&mut state, first_generation);
        let (_second, second_generation) =
            super::begin_managed_termination(&mut state, "Managed backend is restarting");
        assert_ne!(first_generation, second_generation);
        super::finish_managed_termination(&mut state, first_generation);
        assert_eq!(state.terminating, Some(second_generation));
        super::finish_managed_termination(&mut state, second_generation);
        assert_eq!(state.terminating, None);
    }

    #[test]
    fn health_response_ready_requires_scriber_contract() {
        let response = concat!(
            "HTTP/1.1 200 OK\r\n",
            "Content-Type: application/json\r\n",
            "\r\n",
            r#"{"ok":true,"apiVersion":"1","runtimeMode":"python-web"}"#
        );

        assert!(health_response_ready(response));
    }

    #[test]
    fn youtube_browser_deep_link_accepts_only_the_exact_versioned_contract() {
        let raw = "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&title=Ein%20Titel%20%C3%BCber%20KI&channel=Beispiel";
        let request = parse_youtube_deep_link(raw).expect("valid browser handoff");
        assert_eq!(
            request,
            YoutubeDeepLinkRequest {
                video_id: "0wEjbSYNUM8".to_string(),
                title: Some("Ein Titel über KI".to_string()),
                channel: Some("Beispiel".to_string()),
            }
        );
        assert_eq!(
            youtube_deep_link_request_from_args(["scriber-desktop.exe", "--ignored", raw]),
            Some(request.clone())
        );

        let path = youtube_import_navigation_path(&request, "0123456789abcdef0123456789abcdef");
        let parsed =
            url::Url::parse(&format!("http://tauri.localhost{path}")).expect("navigation path URL");
        let query = parsed
            .query_pairs()
            .map(|(key, value)| (key.into_owned(), value.into_owned()))
            .collect::<std::collections::HashMap<_, _>>();
        assert_eq!(
            query.get("browserVideo").map(String::as_str),
            Some("0wEjbSYNUM8")
        );
        assert_eq!(
            query.get("browserTitle").map(String::as_str),
            Some("Ein Titel über KI")
        );
        assert_eq!(
            query.get("browserChannel").map(String::as_str),
            Some("Beispiel")
        );
        assert_eq!(
            query.get("browserRequest").map(String::as_str),
            Some("0123456789abcdef0123456789abcdef")
        );
    }

    #[test]
    fn youtube_browser_deep_link_rejects_ambiguous_or_untrusted_shapes() {
        for raw in [
            "https://youtube/transcribe?v=1&video=0wEjbSYNUM8",
            "scriber://evil/transcribe?v=1&video=0wEjbSYNUM8",
            "scriber://youtube/other?v=1&video=0wEjbSYNUM8",
            "scriber://youtube/transcribe?video=0wEjbSYNUM8",
            "scriber://youtube/transcribe?v=2&video=0wEjbSYNUM8",
            "scriber://youtube/transcribe?v=1&video=too-short",
            "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&video=abcdefghijk",
            "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&unknown=value",
            "scriber://user@youtube/transcribe?v=1&video=0wEjbSYNUM8",
            "scriber://youtube:42/transcribe?v=1&video=0wEjbSYNUM8",
            "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8#fragment",
            "scriber://youtube/transcribe?v=1&video=0wEjbSYNUM8&title=%00bad",
        ] {
            assert!(parse_youtube_deep_link(raw).is_none(), "accepted {raw}");
        }
    }

    fn runtime_policy_fixture(
        root: &std::path::Path,
        flavor: &str,
        tail: bool,
        jit_available: bool,
        jit_expected: bool,
    ) -> BackendCommandSpec {
        let internal = root.join("_internal");
        fs::create_dir_all(&internal).expect("create internal runtime");
        fs::write(internal.join("python314.dll"), b"dll!").expect("write runtime dll");
        fs::write(
            root.join("python-runtime-manifest.json"),
            serde_json::to_vec(&serde_json::json!({
                "schemaVersion": 1,
                "name": "scriber-python-runtime-policy",
                "python": {
                    "version": "3.14.9",
                    "cacheTag": "cpython-314",
                    "dll": {
                        "path": "_internal/python314.dll",
                        "length": 4,
                        "sha256": "0".repeat(64),
                    }
                },
                "runtimeFlavor": flavor,
                "variantId": match (flavor, jit_expected) {
                    ("Official", false) => "O0",
                    ("Official", true) => "O1",
                    ("ClangPgo", false) => "C0",
                    ("ClangPgo", true) => "C1",
                    ("ClangPgoTail", false) => "T0",
                    ("ClangPgoTail", true) => "T1",
                    _ => "invalid",
                },
                "compiler": if flavor == "Official" { "MSC v.1944 64 bit (AMD64)" } else { "Clang 19.1.7" },
                "tailCallInterpreter": tail,
                "jit": {
                    "available": jit_available,
                    "expected": jit_expected,
                    "active": jit_expected,
                },
                "runtimeLockSha256": "1".repeat(64),
            }))
            .expect("serialize policy"),
        )
        .expect("write runtime policy");
        BackendCommandSpec {
            program: root.join("scriber-backend.exe"),
            args: Vec::new(),
            working_dir: root.to_path_buf(),
            launch_kind: "sidecar".to_string(),
        }
    }

    #[test]
    fn python_runtime_policy_selects_explicit_disabled_jit() {
        let root = env::temp_dir().join(format!(
            "scriber-python-policy-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let spec = runtime_policy_fixture(&root, "Official", false, true, false);
        let selected = python_runtime_environment(&spec).expect("valid runtime policy");
        let expected_manifest = root.join("python-runtime-manifest.json");

        assert_eq!(selected.jit, "0");
        assert_eq!(
            selected.manifest_path.as_deref(),
            Some(expected_manifest.as_path())
        );
        assert_eq!(selected.runtime_lock_sha256, Some("1".repeat(64)));
        fs::remove_dir_all(root).expect("remove runtime fixture");
    }

    #[test]
    fn python_runtime_policy_rejects_inconsistent_tail_and_jit() {
        let root = env::temp_dir().join(format!(
            "scriber-python-policy-invalid-{}",
            uuid::Uuid::new_v4().simple()
        ));
        let spec = runtime_policy_fixture(&root, "ClangPgo", true, false, true);
        let error = python_runtime_environment(&spec).expect_err("invalid policy must fail");

        assert!(error.contains("runtime flavor") || error.contains("JIT policy"));
        fs::remove_dir_all(root).expect("remove runtime fixture");
    }

    #[test]
    fn backend_log_messages_hash_paths_and_process_ids() {
        let program =
            PathBuf::from(r"C:\Users\private-user\AppData\Local\Scriber\scriber-backend.exe");
        let data_dir = PathBuf::from(r"C:\Users\private-user\AppData\Roaming\Scriber");
        let starting = backend_starting_log_message("sidecar", &program, 8765, &data_dir);
        let started = backend_started_log_message(424_242, "sidecar");
        let spawn_error = backend_spawn_failed_message(
            &program,
            &std::io::Error::new(std::io::ErrorKind::NotFound, "missing"),
        );

        assert!(starting.contains("program_label=scriber-backend.exe"));
        assert!(starting.contains(&format!(
            "program_path_hash={}",
            diagnostic_path_hash(&program)
        )));
        assert!(starting.contains(&format!(
            "data_dir_hash={}",
            diagnostic_path_hash(&data_dir)
        )));
        assert!(!starting.contains("private-user"));
        assert!(!spawn_error.contains("private-user"));
        assert!(started.contains(&format!("pid_hash={}", diagnostic_process_id_hash(424_242))));
        assert!(!started.contains("pid=424242"));
    }

    #[test]
    fn backend_exit_metadata_omits_the_raw_process_id() {
        let payload = backend_exit_metadata_payload(424_242, "sidecar", "exit code: 1");
        let expected_pid_hash = diagnostic_process_id_hash(424_242);

        assert!(payload.get("pid").is_none());
        assert_eq!(
            payload.get("pidHash").and_then(|value| value.as_str()),
            Some(expected_pid_hash.as_str()),
        );
        assert!(!payload.to_string().contains("424242"));
    }

    #[test]
    fn backend_status_command_payload_omits_the_raw_process_id() {
        let status = BackendStatus {
            base_url: "http://127.0.0.1:8765".to_string(),
            running: true,
            ready: true,
            starting: false,
            managed: true,
            pid: Some(424_242),
            message: "ready".to_string(),
            runtime_mode: "tauri-supervised".to_string(),
            launch_kind: "sidecar".to_string(),
        };
        let payload = serde_json::to_value(status).expect("backend status must serialize");

        assert!(payload.get("pid").is_none());
        assert!(!payload.to_string().contains("424242"));
    }

    fn backend_status_fixture() -> BackendStatus {
        BackendStatus {
            base_url: "http://127.0.0.1:8765".to_string(),
            running: false,
            ready: false,
            starting: false,
            managed: true,
            pid: None,
            message: "Backend not started".to_string(),
            runtime_mode: "tauri-supervised".to_string(),
            launch_kind: "sidecar".to_string(),
        }
    }

    #[test]
    fn backend_status_changes_track_startup_failure_and_recovery() {
        let mut tracker = BackendStatusChangeTracker::default();
        let mut status = backend_status_fixture();
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        status.running = true;
        status.starting = true;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        status.ready = true;
        status.starting = false;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        // A failed health check is meaningful even while the child still runs.
        status.ready = false;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        status.running = false;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        status.running = true;
        status.starting = true;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        status.ready = true;
        status.starting = false;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));
    }

    #[test]
    fn backend_status_changes_ignore_diagnostic_message_and_process_metadata() {
        let mut tracker = BackendStatusChangeTracker::default();
        let mut status = backend_status_fixture();
        status.running = true;
        status.starting = true;
        assert!(tracker.observe(&status));

        for attempt in 1..=5 {
            status.message = format!("Managed backend is starting (health attempt {attempt})");
            status.pid = Some(attempt);
            assert!(!tracker.observe(&status));
        }
    }

    #[test]
    fn backend_status_changes_track_backend_url_without_a_readiness_change() {
        let mut tracker = BackendStatusChangeTracker::default();
        let mut status = backend_status_fixture();
        status.running = true;
        status.ready = true;
        assert!(tracker.observe(&status));

        status.base_url = "http://127.0.0.1:8766".to_string();
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));
    }

    #[test]
    fn backend_status_changes_track_starting_without_a_running_or_ready_change() {
        let mut tracker = BackendStatusChangeTracker::default();
        let mut status = backend_status_fixture();
        status.running = true;
        assert!(tracker.observe(&status));

        status.starting = true;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));

        status.starting = false;
        assert!(tracker.observe(&status));
        assert!(!tracker.observe(&status));
    }

    #[cfg(windows)]
    #[test]
    fn child_exit_wait_respects_deadline() {
        let mut child = std::process::Command::new("cmd")
            .args(["/C", "ping -n 30 127.0.0.1 >NUL"])
            .spawn()
            .expect("spawn long-running child");
        let started = Instant::now();

        assert!(!wait_for_child_exit(&mut child, Duration::from_millis(20)));
        assert!(started.elapsed() < Duration::from_millis(500));

        let _ = child.kill();
        let _ = child.wait();
    }

    #[test]
    fn health_response_ready_rejects_generic_ok_payload() {
        let response = concat!(
            "HTTP/1.1 200 OK\r\n",
            "Content-Type: application/json\r\n",
            "\r\n",
            r#"{"ok":true}"#
        );

        assert!(!health_response_ready(response));
    }

    #[test]
    fn health_response_ready_rejects_non_success_status() {
        let response = concat!(
            "HTTP/1.1 503 Service Unavailable\r\n",
            "Content-Type: application/json\r\n",
            "\r\n",
            r#"{"ok":true,"apiVersion":"1","runtimeMode":"python-web"}"#
        );

        assert!(!health_response_ready(response));
    }

    #[test]
    fn external_backend_attachment_requires_the_shell_session_token() {
        assert!(!super::backend_ready_for_snapshot(
            true, false, false, false
        ));
        assert!(super::backend_ready_for_snapshot(true, true, false, false));
        assert!(super::backend_ready_for_snapshot(true, false, true, false));
        assert!(!super::backend_ready_for_snapshot(true, true, false, true));
        assert!(!super::backend_ready_for_snapshot(
            false, true, false, false
        ));
    }

    #[test]
    fn backend_readiness_snapshot_requires_the_same_child_identity_after_relock() {
        assert!(super::backend_snapshot_identity_matches(
            super::DEFAULT_PORT,
            super::DEFAULT_PORT,
            Some(41),
            Some(41),
        ));
        assert!(super::backend_snapshot_identity_matches(
            super::DEFAULT_PORT,
            super::DEFAULT_PORT,
            None,
            None,
        ));
        assert!(!super::backend_snapshot_identity_matches(
            super::DEFAULT_PORT,
            super::DEFAULT_PORT,
            Some(41),
            None,
        ));
        assert!(!super::backend_snapshot_identity_matches(
            super::DEFAULT_PORT,
            super::DEFAULT_PORT,
            None,
            Some(42),
        ));
        assert!(!super::backend_snapshot_identity_matches(
            super::DEFAULT_PORT,
            super::DEFAULT_PORT + 1,
            Some(41),
            Some(41),
        ));
    }

    #[test]
    fn pending_navigation_acknowledgement_cannot_clear_a_newer_request() {
        let state = super::PendingNavigationState::default();
        let first = state.queue("/meetings");
        assert_eq!(state.pending(), Some(first.clone()));

        let second = state.queue("/settings");
        assert!(second.navigation_id > first.navigation_id);
        assert!(!state.acknowledge(first.navigation_id));
        assert_eq!(state.pending(), Some(second.clone()));
        assert!(state.acknowledge(second.navigation_id));
        assert_eq!(state.pending(), None);
    }

    #[test]
    fn authenticated_runtime_identity_requires_scriber_contract_fields() {
        assert!(super::runtime_identity_ready(&serde_json::json!({
            "apiVersion": "1",
            "runtimeMode": "tauri-supervised"
        })));
        assert!(!super::runtime_identity_ready(&serde_json::json!({
            "ok": true
        })));
    }

    #[test]
    fn public_health_cannot_attach_to_a_backend_with_another_session_token() {
        let listener = TcpListener::bind((DEFAULT_HOST, 0)).expect("bind runtime probe server");
        let port = listener.local_addr().expect("probe server address").port();
        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accept runtime probe");
            let mut request = [0_u8; 4096];
            let bytes = stream.read(&mut request).expect("read runtime probe");
            let request = String::from_utf8_lossy(&request[..bytes]);
            assert!(request.starts_with("GET /api/runtime HTTP/1.1\r\n"));
            assert!(request.contains("X-Scriber-Token: new-shell-token\r\n"));
            stream
                .write_all(
                    b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                )
                .expect("write unauthorized response");
        });
        let access = BackendAccess {
            base_url: format!("http://{DEFAULT_HOST}:{port}"),
            session_token: "new-shell-token".to_string(),
            benchmark_activation_enabled: false,
        };

        assert!(!super::authenticated_backend_ready(&access));
        server.join().expect("runtime probe server joins");
    }

    #[test]
    fn managed_backend_start_timeout_waits_for_grace_period() {
        let now = Instant::now();

        assert!(!managed_backend_start_timed_out(None, now));
        assert!(!managed_backend_start_timed_out(
            Some(now - (BACKEND_START_TIMEOUT - Duration::from_secs(1))),
            now
        ));
        assert!(managed_backend_start_timed_out(
            Some(now - BACKEND_START_TIMEOUT),
            now
        ));
    }

    #[test]
    fn hotkey_registration_retries_once_after_backend_ready() {
        assert!(!should_refresh_hotkey_after_backend_ready(false, false));
        assert!(!should_refresh_hotkey_after_backend_ready(true, true));
        assert!(should_refresh_hotkey_after_backend_ready(true, false));

        let after_transient_error = super::hotkey_refresh_completed_after_attempt(false, false);
        assert!(!after_transient_error);
        assert!(should_refresh_hotkey_after_backend_ready(
            true,
            after_transient_error
        ));

        let after_success =
            super::hotkey_refresh_completed_after_attempt(after_transient_error, true);
        assert!(after_success);
        assert!(!should_refresh_hotkey_after_backend_ready(
            true,
            after_success
        ));
    }

    #[test]
    fn missing_backend_hotkeys_use_the_fresh_install_defaults() {
        let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));

        assert_eq!(config.hotkey, super::DEFAULT_LIVE_MIC_HOTKEY);
        assert_eq!(
            config.post_processing_hotkey,
            super::DEFAULT_POST_PROCESSING_HOTKEY
        );
        assert!(config.post_processing_enabled);
        assert_eq!(config.meeting_hotkey, super::DEFAULT_MEETING_HOTKEY);
        assert_eq!(config.mode, "toggle");
    }

    #[test]
    fn post_processing_registration_failure_does_not_block_meetings() {
        let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));
        let mut attempted = Vec::new();
        let outcome = super::register_optional_hotkeys(&config, |hotkey| {
            attempted.push(hotkey.to_string());
            if hotkey == super::DEFAULT_POST_PROCESSING_HOTKEY {
                Err("occupied".to_string())
            } else {
                Ok(())
            }
        });

        assert!(outcome.post_processing_hotkey.is_empty());
        assert_eq!(outcome.meeting_hotkey, super::DEFAULT_MEETING_HOTKEY);
        assert!(!outcome.meeting_fallback);
        assert_eq!(outcome.errors.len(), 1);
        assert_eq!(
            attempted,
            vec![
                super::DEFAULT_POST_PROCESSING_HOTKEY.to_string(),
                super::DEFAULT_MEETING_HOTKEY.to_string()
            ]
        );
    }

    #[test]
    fn occupied_meeting_default_uses_the_documented_fallback() {
        let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));
        let outcome = super::register_optional_hotkeys(&config, |hotkey| {
            if hotkey == super::DEFAULT_MEETING_HOTKEY {
                Err("occupied".to_string())
            } else {
                Ok(())
            }
        });

        assert_eq!(
            outcome.post_processing_hotkey,
            super::DEFAULT_POST_PROCESSING_HOTKEY
        );
        assert_eq!(outcome.meeting_hotkey, super::MEETING_HOTKEY_FALLBACK);
        assert!(outcome.meeting_fallback);
        assert!(outcome.errors.is_empty());
    }

    #[test]
    fn double_meeting_registration_failure_is_not_reported_as_complete() {
        let config = super::backend_hotkey_config_from_value(&serde_json::json!({}));
        let outcome = super::register_optional_hotkeys(&config, |hotkey| {
            if hotkey == super::DEFAULT_POST_PROCESSING_HOTKEY {
                Ok(())
            } else {
                Err("occupied".to_string())
            }
        });

        assert!(outcome.meeting_hotkey.is_empty());
        assert!(!outcome.meeting_fallback);
        assert_eq!(outcome.errors.len(), 1);
        assert!(outcome.errors[0].contains(super::MEETING_HOTKEY_FALLBACK));
    }

    #[test]
    fn meeting_hotkey_reveals_the_meeting_workspace_only() {
        assert_eq!(
            super::workspace_path_for_hotkey_action(super::MEETING_HOTKEY_BACKEND_PATH),
            Some(super::MEETING_WORKSPACE_PATH)
        );
        assert_eq!(
            super::workspace_path_for_hotkey_action("/api/live-mic/toggle"),
            None
        );
    }

    #[test]
    fn window_visibility_accepts_window_with_enough_visible_area() {
        assert!(super::physical_rect_has_min_visible_area(
            1800, 900, 900, 700, 0, 0, 1920, 1080, 96
        ));
        assert!(super::physical_rect_has_min_visible_area(
            0, 0, 900, 700, 0, 0, 1920, 1080, 96
        ));
    }

    #[test]
    fn window_visibility_rejects_offscreen_or_tiny_slivers() {
        assert!(!super::physical_rect_has_min_visible_area(
            2200, 100, 900, 700, 0, 0, 1920, 1080, 96
        ));
        assert!(!super::physical_rect_has_min_visible_area(
            1900, 100, 900, 700, 0, 0, 1920, 1080, 96
        ));
    }

    #[test]
    fn backend_start_timeout_can_be_overridden_for_smoke_tests() {
        let previous = std::env::var(BACKEND_START_TIMEOUT_ENV).ok();
        std::env::set_var(BACKEND_START_TIMEOUT_ENV, "1250");

        assert_eq!(backend_start_timeout(), Duration::from_millis(1250));

        match previous {
            Some(value) => std::env::set_var(BACKEND_START_TIMEOUT_ENV, value),
            None => std::env::remove_var(BACKEND_START_TIMEOUT_ENV),
        }
    }

    #[test]
    fn managed_backend_unhealthy_timeout_triggers_recovery() {
        let started = Instant::now();
        let timeout = super::backend_unhealthy_timeout();

        assert!(!super::managed_backend_unhealthy_timed_out(
            Some(started),
            started + timeout.saturating_sub(Duration::from_millis(1)),
        ));
        assert!(super::managed_backend_unhealthy_timed_out(
            Some(started),
            started + timeout,
        ));
    }

    #[test]
    fn env_duration_ms_clamps_smoke_values() {
        const TEST_ENV: &str = "SCRIBER_TEST_DURATION_MS";
        let previous = std::env::var(TEST_ENV).ok();

        std::env::set_var(TEST_ENV, "50");
        assert_eq!(
            env_duration_ms(
                TEST_ENV,
                Duration::from_millis(500),
                Duration::from_millis(100),
                Duration::from_millis(1000),
            ),
            Duration::from_millis(100)
        );

        std::env::set_var(TEST_ENV, "1500");
        assert_eq!(
            env_duration_ms(
                TEST_ENV,
                Duration::from_millis(500),
                Duration::from_millis(100),
                Duration::from_millis(1000),
            ),
            Duration::from_millis(1000)
        );

        match previous {
            Some(value) => std::env::set_var(TEST_ENV, value),
            None => std::env::remove_var(TEST_ENV),
        }
    }

    #[test]
    fn shell_menu_smoke_actions_accept_only_safe_smoke_commands() {
        assert_eq!(
            parse_shell_menu_smoke_actions(
                "show-window, unknown; copy-recent hotkey-press hotkey-release overlay-initializing overlay-recording overlay-transcribing overlay-hide quit open",
            ),
            vec![
                ShellMenuSmokeAction::ShowWindow,
                ShellMenuSmokeAction::CopyRecent,
                ShellMenuSmokeAction::HotkeyPress,
                ShellMenuSmokeAction::HotkeyRelease,
                ShellMenuSmokeAction::OverlayInitializing,
                ShellMenuSmokeAction::OverlayRecording,
                ShellMenuSmokeAction::OverlayTranscribing,
                ShellMenuSmokeAction::OverlayHide,
                ShellMenuSmokeAction::Quit,
                ShellMenuSmokeAction::ShowWindow,
            ]
        );
        assert!(parse_shell_menu_smoke_actions("copy-transcript secret").is_empty());
    }

    #[test]
    fn resolve_session_token_prefers_environment_and_can_generate() {
        let previous = std::env::var(SESSION_TOKEN_ENV).ok();

        std::env::set_var(SESSION_TOKEN_ENV, "known-token");
        assert_eq!(resolve_session_token(), "known-token");

        std::env::remove_var(SESSION_TOKEN_ENV);
        assert!(resolve_session_token().len() >= 32);

        match previous {
            Some(value) => std::env::set_var(SESSION_TOKEN_ENV, value),
            None => std::env::remove_var(SESSION_TOKEN_ENV),
        }
    }

    #[cfg(windows)]
    #[test]
    fn single_instance_guard_blocks_second_acquisition() {
        let name = format!("Local\\ScriberDesktopTest-{}", unique_test_id());
        let first = acquire_single_instance_guard(&name).unwrap();

        let second = acquire_single_instance_guard(&name);
        assert!(matches!(second, Err(message) if message.contains("already running")));
        let restore_signal = unsafe {
            windows_sys::Win32::System::Threading::WaitForSingleObject(first.show_event, 0)
        };
        assert_eq!(
            restore_signal,
            windows_sys::Win32::Foundation::WAIT_OBJECT_0,
            "a second launch must ask the primary instance to restore its window"
        );

        drop(first);
        let third = acquire_single_instance_guard(&name);
        assert!(third.is_ok());
    }

    #[cfg(windows)]
    #[test]
    fn single_instance_guard_hands_a_valid_youtube_link_to_the_primary_instance() {
        use super::{
            acquire_single_instance_guard_with_youtube_request, drain_single_instance_deep_links,
            single_instance_deep_link_queue_dir,
        };

        let name = format!("Local\\ScriberDesktopDeepLinkTest-{}", unique_test_id());
        let queue_dir = single_instance_deep_link_queue_dir(&name);
        let first = acquire_single_instance_guard(&name).expect("primary instance guard");
        let request = YoutubeDeepLinkRequest {
            video_id: "0wEjbSYNUM8".to_string(),
            title: Some("FORBIDDEN_PRIVATE_TITLE".to_string()),
            channel: Some("FORBIDDEN_PRIVATE_CHANNEL".to_string()),
        };

        let second = acquire_single_instance_guard_with_youtube_request(&name, Some(&request));
        let message = match second {
            Err(message) => message,
            Ok(_) => panic!("the secondary instance must exit"),
        };
        assert!(message.contains("queued a validated YouTube browser handoff"));
        assert!(!message.contains("0wEjbSYNUM8"));
        assert!(!message.contains("FORBIDDEN_PRIVATE_TITLE"));
        assert!(!message.contains("FORBIDDEN_PRIVATE_CHANNEL"));

        let drained = drain_single_instance_deep_links(&name, first.started_at_ms);
        assert_eq!(drained, vec![request]);
        let restore_signal = unsafe {
            windows_sys::Win32::System::Threading::WaitForSingleObject(first.show_event, 0)
        };
        assert_eq!(
            restore_signal,
            windows_sys::Win32::Foundation::WAIT_OBJECT_0,
            "the handoff must also restore the hidden primary window"
        );

        drop(first);
        if let Ok(entries) = fs::read_dir(&queue_dir) {
            for entry in entries.flatten() {
                let _ = fs::remove_file(entry.path());
            }
        }
        let _ = fs::remove_dir(&queue_dir);
    }

    #[test]
    fn find_backend_executable_in_dirs_prefers_earlier_directory() {
        let first = unique_test_dir("sidecar-first");
        let second = unique_test_dir("sidecar-second");
        fs::create_dir_all(&first).unwrap();
        fs::create_dir_all(&second).unwrap();
        let first_sidecar = first.join(backend_executable_names()[0]);
        let second_sidecar = second.join(backend_executable_names()[0]);
        fs::write(&first_sidecar, b"first").unwrap();
        fs::write(&second_sidecar, b"second").unwrap();

        let found = find_backend_executable_in_dirs(
            &[first.clone(), second.clone()],
            backend_executable_names(),
        );

        assert_eq!(found, Some(first_sidecar));
        let _ = fs::remove_dir_all(first);
        let _ = fs::remove_dir_all(second);
    }

    #[test]
    fn backend_executable_override_rejects_unapproved_name() {
        let previous = std::env::var("SCRIBER_BACKEND_EXE").ok();
        let dir = unique_test_dir("sidecar-override");
        fs::create_dir_all(&dir).unwrap();
        let executable = dir.join("not-scriber-backend.exe");
        fs::write(&executable, b"test").unwrap();
        std::env::set_var("SCRIBER_BACKEND_EXE", &executable);

        let result = find_backend_executable(None);

        assert!(matches!(
            result,
            Err(message) if message.contains("must point to a Scriber backend sidecar executable")
        ));
        match previous {
            Some(value) => std::env::set_var("SCRIBER_BACKEND_EXE", value),
            None => std::env::remove_var("SCRIBER_BACKEND_EXE"),
        }
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn autostart_command_quotes_executable_path() {
        let exe = PathBuf::from(r"C:\Program Files\Scriber\scriber-desktop.exe");

        assert_eq!(
            autostart_command_for_exe(&exe),
            r#""C:\Program Files\Scriber\scriber-desktop.exe""#
        );
    }

    #[test]
    fn autostart_command_match_accepts_quoted_and_unquoted_path() {
        assert!(autostart_commands_match(
            r#"C:\Program Files\Scriber\scriber-desktop.exe"#,
            r#""C:\Program Files\Scriber\scriber-desktop.exe""#
        ));
    }

    #[test]
    fn autostart_command_match_rejects_legacy_tray_command() {
        assert!(!autostart_commands_match(
            r#""C:\Python313\python.exe" "C:\Scriber\src\tray.py""#,
            r#""C:\Program Files\Scriber\scriber-desktop.exe""#
        ));
    }

    #[test]
    fn desktop_autostart_default_is_enabled_unless_disabled_by_environment() {
        let previous = std::env::var(AUTOSTART_DEFAULT_ENV).ok();

        std::env::remove_var(AUTOSTART_DEFAULT_ENV);
        assert!(desktop_autostart_default_enabled());

        std::env::set_var(AUTOSTART_DEFAULT_ENV, "0");
        assert!(!desktop_autostart_default_enabled());

        std::env::set_var(AUTOSTART_DEFAULT_ENV, "false");
        assert!(!desktop_autostart_default_enabled());

        std::env::set_var(AUTOSTART_DEFAULT_ENV, "1");
        assert!(desktop_autostart_default_enabled());

        match previous {
            Some(value) => std::env::set_var(AUTOSTART_DEFAULT_ENV, value),
            None => std::env::remove_var(AUTOSTART_DEFAULT_ENV),
        }
    }

    #[test]
    fn persisted_autostart_choice_is_strict_and_whitespace_tolerant() {
        assert_eq!(parse_desktop_autostart_user_choice("enabled\n"), Some(true));
        assert_eq!(
            parse_desktop_autostart_user_choice(" disabled \r\n"),
            Some(false)
        );
        assert_eq!(parse_desktop_autostart_user_choice("true"), None);
        assert_eq!(parse_desktop_autostart_user_choice(""), None);
    }

    #[test]
    fn env_flag_enabled_accepts_common_negative_values() {
        for value in ["0", "false", "no", "off", "disabled"] {
            assert!(!env_flag_enabled(value));
        }
        for value in ["", "1", "true", "yes", "enabled"] {
            assert!(env_flag_enabled(value));
        }
    }

    #[test]
    fn normalize_global_shortcut_matches_tauri_syntax() {
        assert_eq!(normalize_global_shortcut("Ctrl + Alt + S"), "ctrl+alt+s");
        assert_eq!(normalize_global_shortcut("ctrl+shift+s"), "ctrl+shift+s");
    }

    #[test]
    fn normalize_hotkey_mode_falls_back_to_toggle() {
        assert_eq!(normalize_hotkey_mode("push_to_talk"), "push_to_talk");
        assert_eq!(normalize_hotkey_mode("toggle"), "toggle");
        assert_eq!(normalize_hotkey_mode("unexpected"), "toggle");
    }

    #[test]
    fn remote_desktop_hotkeys_require_explicit_boolean_opt_in() {
        use super::backend_hotkey_config_from_value;
        use serde_json::json;

        for value in [
            json!({}),
            json!({"remoteDesktopHotkeys": "true"}),
            json!({"remoteDesktopHotkeys": false}),
        ] {
            assert!(!backend_hotkey_config_from_value(&value).remote_desktop_hotkeys);
        }
        assert!(
            backend_hotkey_config_from_value(&json!({"remoteDesktopHotkeys": true}))
                .remote_desktop_hotkeys
        );
    }

    #[test]
    fn desktop_hotkey_toggle_dispatches_backend_toggle_only_on_press() {
        let state = DesktopHotkeyState::new();
        let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
        state.set_registered(
            "ctrl+alt+s".to_string(),
            String::new(),
            false,
            String::new(),
            "toggle".to_string(),
            "registered".to_string(),
        );
        let now = Instant::now();

        assert_eq!(
            state
                .action_for_event(primary_id, ShortcutState::Pressed, now)
                .map(|action| action.path),
            Some("/api/live-mic/toggle")
        );
        assert_eq!(
            state
                .action_for_event(
                    primary_id,
                    ShortcutState::Pressed,
                    now + HOTKEY_DISPATCH_DEBOUNCE - Duration::from_millis(1)
                )
                .map(|action| action.path),
            None
        );
        assert_eq!(
            state
                .action_for_event(
                    primary_id,
                    ShortcutState::Released,
                    now + HOTKEY_DISPATCH_DEBOUNCE
                )
                .map(|action| action.path),
            None
        );
        assert_eq!(
            state
                .action_for_event(
                    primary_id,
                    ShortcutState::Pressed,
                    now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1)
                )
                .map(|action| action.path),
            Some("/api/live-mic/toggle")
        );
    }

    #[test]
    fn desktop_hotkey_capture_suspension_blocks_dispatch() {
        let state = DesktopHotkeyState::new();
        let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
        state.set_registered(
            "ctrl+alt+s".to_string(),
            String::new(),
            false,
            String::new(),
            "toggle".to_string(),
            "registered".to_string(),
        );
        let now = Instant::now();

        state.set_capture_suspended(true, "suspended".to_string());
        let suspended_status = state.status();
        assert!(suspended_status.capture_suspended);
        assert!(!suspended_status.registered);
        assert_eq!(
            state
                .action_for_event(primary_id, ShortcutState::Pressed, now)
                .map(|action| action.path),
            None
        );
        assert_eq!(
            state
                .action_for_event(
                    primary_id,
                    ShortcutState::Released,
                    now + Duration::from_millis(25)
                )
                .map(|action| action.path),
            None
        );

        state.set_capture_suspended(false, "resuming".to_string());
        state.set_registered(
            "ctrl+alt+s".to_string(),
            String::new(),
            false,
            String::new(),
            "toggle".to_string(),
            "registered".to_string(),
        );
        assert!(!state.status().capture_suspended);
        assert_eq!(
            state
                .action_for_event(
                    primary_id,
                    ShortcutState::Pressed,
                    now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1)
                )
                .map(|action| action.path),
            Some("/api/live-mic/toggle")
        );
    }

    #[test]
    fn desktop_hotkey_state_detects_already_registered_config() {
        let state = DesktopHotkeyState::new();
        assert!(!state.is_registered_config("ctrl+alt+s", "", false, "", "toggle"));

        state.set_registered(
            "ctrl+alt+s".to_string(),
            "ctrl+shift+p".to_string(),
            true,
            "ctrl+alt+m".to_string(),
            "toggle".to_string(),
            "registered".to_string(),
        );
        assert!(state.is_registered_config(
            "ctrl+alt+s",
            "ctrl+shift+p",
            true,
            "ctrl+alt+m",
            "toggle"
        ));
        assert!(!state.is_registered_config(
            "ctrl+shift+s",
            "ctrl+shift+p",
            true,
            "ctrl+alt+m",
            "toggle"
        ));
        assert!(!state.is_registered_config(
            "ctrl+alt+s",
            "ctrl+shift+x",
            true,
            "ctrl+alt+m",
            "toggle"
        ));
        assert!(!state.is_registered_config(
            "ctrl+alt+s",
            "ctrl+shift+p",
            true,
            "ctrl+alt+x",
            "toggle"
        ));
        assert!(!state.is_registered_config(
            "ctrl+alt+s",
            "ctrl+shift+p",
            true,
            "ctrl+alt+m",
            "push_to_talk"
        ));

        state.set_capture_suspended(true, "suspended".to_string());
        assert!(!state.is_registered_config(
            "ctrl+alt+s",
            "ctrl+shift+p",
            true,
            "ctrl+alt+m",
            "toggle"
        ));
    }

    #[test]
    fn desktop_hotkey_state_recovers_after_lock_poisoning() {
        let state = DesktopHotkeyState::new();
        let poisoned = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = state.inner.lock().expect("hotkey lock");
            panic!("synthetic hotkey state failure");
        }));
        assert!(poisoned.is_err());

        state.set_registered(
            "Ctrl+Alt+Space".to_string(),
            String::new(),
            false,
            String::new(),
            "toggle".to_string(),
            "ready".to_string(),
        );

        let status = state.status();
        assert!(status.registered);
        assert!(status.available);
        assert_eq!(status.hotkey, "Ctrl+Alt+Space");
        assert_eq!(status.message, "ready");
    }

    #[test]
    fn desktop_push_to_talk_keeps_ordered_gesture_identity_across_delayed_dispatch() {
        let state = DesktopHotkeyState::new();
        let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
        let replacement_id = shortcut_id_for_hotkey("ctrl+alt+t").unwrap();
        state.set_registered(
            "ctrl+alt+s".to_string(),
            String::new(),
            false,
            String::new(),
            "push_to_talk".to_string(),
            "registered".to_string(),
        );
        let now = Instant::now();
        let press = state
            .action_for_event(primary_id, ShortcutState::Pressed, now)
            .unwrap();
        // A held key may produce another native press after the debounce window.
        // It must not create a successor gesture that this release cannot own.
        assert_eq!(
            state.action_for_event(
                primary_id,
                ShortcutState::Pressed,
                now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1)
            ),
            None
        );
        state.set_registered(
            "ctrl+alt+t".to_string(),
            String::new(),
            false,
            String::new(),
            "push_to_talk".to_string(),
            "changed".to_string(),
        );
        let release = state
            .action_for_event(
                primary_id,
                ShortcutState::Released,
                now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(2),
            )
            .unwrap();
        // Materialize the release HTTP body first, as occurs when the press
        // worker is still waiting for the overlay or backend startup.
        let release_body = release.request_body(None).unwrap();
        let press_body = press
            .request_body(Some(
                serde_json::json!({"benchmarkHotkeyMarker": {"sampleId": "kept"}}),
            ))
            .unwrap();
        assert_eq!(press.path, "/api/live-mic/start");
        assert_eq!(release.path, "/api/live-mic/stop-request");
        assert_eq!(press_body["benchmarkHotkeyMarker"]["sampleId"], "kept");
        let first_gesture = press_body["pushToTalk"]["gestureId"].as_str().unwrap();
        assert!(uuid::Uuid::parse_str(first_gesture).is_ok());
        assert_eq!(release_body["pushToTalk"]["gestureId"], first_gesture);
        assert!(
            release_body["pushToTalk"]["revision"].as_u64().unwrap()
                > press_body["pushToTalk"]["revision"].as_u64().unwrap()
        );

        let successor = state
            .action_for_event(
                replacement_id,
                ShortcutState::Pressed,
                now + Duration::from_secs(1),
            )
            .unwrap();
        let successor_body = successor.request_body(None).unwrap();
        assert_ne!(successor_body["pushToTalk"]["gestureId"], first_gesture);
        assert!(
            successor_body["pushToTalk"]["revision"].as_u64().unwrap()
                > release_body["pushToTalk"]["revision"].as_u64().unwrap()
        );
        assert_eq!(
            state.action_for_event(
                primary_id,
                ShortcutState::Released,
                now + Duration::from_secs(2)
            ),
            None
        );
        // Capture-mode suspension must not discard the admitted release either.
        state.set_capture_suspended(true, "editing shortcut".to_string());
        let successor_release = state
            .action_for_event(
                replacement_id,
                ShortcutState::Released,
                now + Duration::from_secs(3),
            )
            .unwrap()
            .request_body(None)
            .unwrap();
        assert_eq!(
            successor_release["pushToTalk"]["gestureId"],
            successor_body["pushToTalk"]["gestureId"]
        );
        assert!(
            successor_release["pushToTalk"]["revision"]
                .as_u64()
                .unwrap()
                > successor_body["pushToTalk"]["revision"].as_u64().unwrap()
        );
    }

    #[test]
    fn desktop_hotkey_post_processing_maps_to_dedicated_toggle() {
        let state = DesktopHotkeyState::new();
        let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
        let post_id = shortcut_id_for_hotkey("ctrl+shift+p").unwrap();
        state.set_registered(
            "ctrl+alt+s".to_string(),
            "ctrl+shift+p".to_string(),
            true,
            "ctrl+alt+m".to_string(),
            "push_to_talk".to_string(),
            "registered".to_string(),
        );
        let now = Instant::now();

        assert_eq!(
            state
                .action_for_event(post_id, ShortcutState::Pressed, now)
                .map(|action| action.path),
            Some("/api/live-mic/toggle-post-processing")
        );
        assert_eq!(
            state
                .action_for_event(
                    post_id,
                    ShortcutState::Released,
                    now + Duration::from_millis(25)
                )
                .map(|action| action.path),
            None
        );
        assert_eq!(
            state
                .action_for_event(
                    primary_id,
                    ShortcutState::Pressed,
                    now + HOTKEY_DISPATCH_DEBOUNCE + Duration::from_millis(1),
                )
                .map(|action| action.path),
            Some("/api/live-mic/start")
        );
    }

    #[test]
    fn live_hotkey_previews_overlay_only_when_starting_capture() {
        assert!(should_show_initializing_overlay_for_hotkey(
            "/api/live-mic/start",
            false
        ));
        assert!(should_show_initializing_overlay_for_hotkey(
            "/api/live-mic/toggle",
            false
        ));
        assert!(should_show_initializing_overlay_for_hotkey(
            "/api/live-mic/toggle-post-processing",
            false
        ));
        assert!(!should_show_initializing_overlay_for_hotkey(
            "/api/live-mic/toggle",
            true
        ));
        assert!(!should_show_initializing_overlay_for_hotkey(
            "/api/meetings/hotkey",
            false
        ));
    }

    #[test]
    fn benchmark_hotkey_marker_is_limited_to_live_mic_start_requests() {
        for path in [
            "/api/live-mic/start",
            "/api/live-mic/start-post-processing",
            "/api/live-mic/toggle",
            "/api/live-mic/toggle-post-processing",
        ] {
            assert!(should_attach_benchmark_hotkey_marker(path, false));
            assert!(!should_attach_benchmark_hotkey_marker(path, true));
        }
        assert!(!should_attach_benchmark_hotkey_marker(
            "/api/meetings/hotkey",
            false
        ));
        assert!(!should_attach_benchmark_hotkey_marker(
            "/api/live-mic/stop-request",
            false
        ));
    }

    #[test]
    fn benchmark_hotkey_run_id_requires_a_non_nil_uuid() {
        assert_eq!(
            normalize_benchmark_uuid("7de1a486-51d4-4f85-9042-b7cbcb30da52"),
            Some("7de1a48651d44f859042b7cbcb30da52".to_string())
        );
        assert_eq!(normalize_benchmark_uuid("not-an-id"), None);
        assert_eq!(
            normalize_benchmark_uuid("00000000-0000-0000-0000-000000000000"),
            None
        );
    }

    #[test]
    fn provider_replay_activation_arm_is_exact_and_consumed_once() {
        let run_id = "7de1a48651d44f859042b7cbcb30da52".to_string();
        let sample_id = "8de1a48651d44f859042b7cbcb30da53".to_string();
        let parsed = super::parse_benchmark_provider_replay_arm(
            &serde_json::json!({
                "runId": run_id,
                "sampleId": sample_id,
                "activationKind": "button",
            }),
            Some(run_id.clone()),
        )
        .expect("valid native activation arm");
        let mut pending = Some(parsed);

        assert_eq!(
            super::take_benchmark_provider_replay_arm_from(
                &mut pending,
                &run_id,
                super::BenchmarkActivationKind::Button,
                false,
            ),
            None
        );
        assert!(pending.is_some());
        assert_eq!(
            super::take_benchmark_provider_replay_arm_from(
                &mut pending,
                &run_id,
                super::BenchmarkActivationKind::Hotkey,
                true,
            ),
            None
        );
        assert!(pending.is_some());
        assert_eq!(
            super::take_benchmark_provider_replay_arm_from(
                &mut pending,
                &run_id,
                super::BenchmarkActivationKind::Button,
                true,
            ),
            Some(Some(sample_id))
        );
        assert!(pending.is_none());
        assert_eq!(
            super::take_benchmark_provider_replay_arm_from(
                &mut pending,
                &run_id,
                super::BenchmarkActivationKind::Button,
                true,
            ),
            Some(None)
        );
    }

    #[test]
    fn provider_replay_activation_arm_rejects_expansion_and_wrong_run() {
        let run_id = "7de1a48651d44f859042b7cbcb30da52".to_string();
        for payload in [
            serde_json::json!({
                "runId": run_id,
                "sampleId": "8de1a48651d44f859042b7cbcb30da53",
                "activationKind": "touch",
            }),
            serde_json::json!({
                "runId": run_id,
                "sampleId": "8de1a48651d44f859042b7cbcb30da53",
                "activationKind": "hotkey",
                "text": "forbidden",
            }),
            serde_json::json!({
                "runId": "9de1a48651d44f859042b7cbcb30da54",
                "sampleId": "8de1a48651d44f859042b7cbcb30da53",
                "activationKind": "hotkey",
            }),
        ] {
            assert!(
                super::parse_benchmark_provider_replay_arm(&payload, Some(run_id.clone())).is_err()
            );
        }
    }

    #[test]
    fn provider_replay_run_id_reaches_only_release_sidecars() {
        let raw = "7de1a486-51d4-4f85-9042-b7cbcb30da52";
        assert_eq!(
            provider_replay_run_id_for_child(raw, true, "sidecar"),
            Some("7de1a48651d44f859042b7cbcb30da52".to_string())
        );
        assert_eq!(
            provider_replay_run_id_for_child(raw, false, "sidecar"),
            None
        );
        assert_eq!(provider_replay_run_id_for_child(raw, true, "source"), None);
        assert_eq!(
            provider_replay_run_id_for_child("not-a-uuid", true, "sidecar"),
            None
        );
        assert_eq!(
            provider_replay_run_id_for_child(
                "00000000-0000-0000-0000-000000000000",
                true,
                "sidecar"
            ),
            None
        );
    }

    #[cfg(windows)]
    #[test]
    fn benchmark_hotkey_callback_marker_uses_windows_qpc() {
        *super::lock_unpoisoned(&super::BENCHMARK_PROVIDER_REPLAY_ARM) = None;
        let state = super::BenchmarkHotkeyState {
            run_id: normalize_benchmark_uuid("7de1a486-51d4-4f85-9042-b7cbcb30da52"),
        };
        let marker = state
            .capture_callback_marker(state.callback_qpc_snapshot(), true)
            .expect("benchmark marker contract")
            .expect("Windows QPC marker");
        assert_eq!(marker.marker, "hotkey_received");
        assert_eq!(marker.source, "tauri_global_shortcut");
        assert_eq!(marker.process_id, std::process::id());
        assert!(marker.qpc_ticks > 0);
        assert!(marker.qpc_frequency > 0);
        assert_eq!(
            marker.timestamp_ns,
            ((i128::from(marker.qpc_ticks) * 1_000_000_000_i128) / i128::from(marker.qpc_frequency))
                as i64
        );
        let payload = serde_json::to_value(&marker).expect("serialize marker");
        let fields = payload
            .as_object()
            .expect("marker object")
            .keys()
            .map(String::as_str)
            .collect::<std::collections::BTreeSet<_>>();
        assert_eq!(
            fields,
            std::collections::BTreeSet::from([
                "marker",
                "processId",
                "qpcFrequency",
                "qpcTicks",
                "runId",
                "sampleId",
                "schemaVersion",
                "source",
                "timestampNs",
            ])
        );
    }

    #[test]
    fn live_hotkey_waits_only_for_a_cold_backend_start() {
        assert!(should_wait_for_hotkey_backend(false, true));
        assert!(!should_wait_for_hotkey_backend(false, false));
        assert!(!should_wait_for_hotkey_backend(true, false));
        assert!(!should_wait_for_hotkey_backend(true, true));
    }

    #[test]
    fn desktop_meeting_hotkey_maps_to_confirmation_endpoint() {
        let state = DesktopHotkeyState::new();
        let meeting_id = shortcut_id_for_hotkey(super::DEFAULT_MEETING_HOTKEY).unwrap();
        state.set_registered(
            super::DEFAULT_LIVE_MIC_HOTKEY.to_string(),
            String::new(),
            false,
            super::DEFAULT_MEETING_HOTKEY.to_string(),
            "toggle".to_string(),
            "registered".to_string(),
        );
        let now = Instant::now();
        assert_eq!(state.status().meeting_hotkey, super::DEFAULT_MEETING_HOTKEY);
        assert_eq!(
            state
                .action_for_event(meeting_id, ShortcutState::Pressed, now)
                .map(|action| action.path),
            Some(super::MEETING_HOTKEY_BACKEND_PATH)
        );
        assert_eq!(
            state
                .action_for_event(
                    meeting_id,
                    ShortcutState::Released,
                    now + Duration::from_millis(20)
                )
                .map(|action| action.path),
            None
        );
    }

    #[test]
    fn desktop_hotkey_primary_wins_when_post_processing_hotkey_matches_primary() {
        let state = DesktopHotkeyState::new();
        let primary_id = shortcut_id_for_hotkey("ctrl+alt+s").unwrap();
        state.set_registered(
            "ctrl+alt+s".to_string(),
            "ctrl+alt+s".to_string(),
            true,
            "ctrl+alt+s".to_string(),
            "toggle".to_string(),
            "registered".to_string(),
        );
        let status = state.status();
        assert_eq!(status.post_processing_hotkey, "");
        assert_eq!(
            state
                .action_for_event(primary_id, ShortcutState::Pressed, Instant::now())
                .map(|action| action.path),
            Some("/api/live-mic/toggle")
        );
    }

    #[test]
    fn native_device_observe_only_log_state_summarizes_noisy_events() {
        let mut state = NativeDeviceObserveOnlyLogState::default();
        let event = super::audio_devices::NativeDeviceEvent::new(
            "property_value_changed",
            "capture",
            "unknown",
            "hash",
        );
        let start = Instant::now();

        let first = state.maybe_summary(&event, start).unwrap();
        assert!(first.contains("count=1"));
        assert!(first.contains("last_kind=property_value_changed"));

        assert!(state
            .maybe_summary(
                &event,
                start + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL - Duration::from_millis(1)
            )
            .is_none());
        let by_interval = state
            .maybe_summary(
                &event,
                start + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL + Duration::from_millis(1),
            )
            .unwrap();
        assert!(by_interval.contains("count=3"));

        for i in 4..NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS {
            assert!(state
                .maybe_summary(
                    &event,
                    start + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL + Duration::from_millis(i),
                )
                .is_none());
        }
        let by_count = state
            .maybe_summary(
                &event,
                start
                    + NATIVE_DEVICE_OBSERVE_ONLY_LOG_INTERVAL
                    + Duration::from_millis(NATIVE_DEVICE_OBSERVE_ONLY_LOG_EVERY_EVENTS),
            )
            .unwrap();
        assert!(by_count.contains("count=1000"));
    }

    #[test]
    fn parse_loopback_backend_url_accepts_localhost_and_default_host() {
        assert_eq!(
            parse_loopback_backend_url("http://127.0.0.1:8765").unwrap(),
            ([127, 0, 0, 1], 8765)
        );
        assert_eq!(
            parse_loopback_backend_url("http://localhost:9999/").unwrap(),
            ([127, 0, 0, 1], 9999)
        );
    }

    #[test]
    fn parse_loopback_backend_url_rejects_non_loopback_host() {
        assert!(parse_loopback_backend_url("http://example.com:8765").is_err());
    }

    #[test]
    fn split_http_response_returns_status_and_body() {
        let response = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{\"ok\":true}";
        let (status, body) = split_http_response(response).unwrap();

        assert_eq!(status, "HTTP/1.1 200 OK");
        assert_eq!(body, "{\"ok\":true}");
    }

    #[test]
    fn backend_response_reader_enforces_byte_limit() {
        let exact = std::io::Cursor::new(b"12345".to_vec());
        assert_eq!(read_backend_response_limited(exact, 5).unwrap(), "12345");

        let oversized = std::io::Cursor::new(b"123456".to_vec());
        let error = read_backend_response_limited(oversized, 5).unwrap_err();
        assert!(error.contains("exceeded 5 bytes"));
    }

    #[test]
    fn backend_http_request_without_body_uses_zero_content_length() {
        let request = build_backend_http_request("POST", "/api/live-mic/toggle", 8765, "", "");

        assert!(request.starts_with("POST /api/live-mic/toggle HTTP/1.1\r\n"));
        assert!(request.contains("Host: 127.0.0.1:8765\r\n"));
        assert!(request.contains("Content-Length: 0\r\n"));
        assert!(!request.contains("Content-Type: application/json\r\n"));
        assert!(request.ends_with("\r\n\r\n"));
    }

    #[test]
    fn backend_http_request_with_json_body_includes_token_and_length() {
        let body = r#"{"source":"tauri","flow":"capture"}"#;
        let request =
            build_backend_http_request("POST", "/api/microphones/refresh", 8765, "secret", body);

        assert!(request.contains("X-Scriber-Token: secret\r\n"));
        assert!(request.contains("Content-Type: application/json\r\n"));
        assert!(request.contains(&format!("Content-Length: {}\r\n", body.len())));
        assert!(request.ends_with(body));
    }

    #[test]
    fn backend_shutdown_request_uses_authenticated_runtime_endpoint() {
        let listener = TcpListener::bind((DEFAULT_HOST, 0)).expect("bind shutdown test server");
        let port = listener
            .local_addr()
            .expect("shutdown server address")
            .port();
        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("accept shutdown request");
            let mut request = Vec::new();
            let mut buffer = [0u8; 1024];
            loop {
                let read = stream.read(&mut buffer).expect("read shutdown request");
                if read == 0 {
                    break;
                }
                request.extend_from_slice(&buffer[..read]);
                if request.windows(4).any(|window| window == b"\r\n\r\n") {
                    break;
                }
            }
            stream
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}",
                )
                .expect("write shutdown response");
            String::from_utf8(request).expect("shutdown request is utf-8")
        });
        let access = BackendAccess {
            base_url: format!("http://{DEFAULT_HOST}:{port}"),
            session_token: "shutdown-secret".to_string(),
            benchmark_activation_enabled: false,
        };

        request_backend_shutdown(&access).expect("shutdown request succeeds");
        let request = server.join().expect("shutdown test server joins");

        assert!(request.starts_with("POST /api/runtime/shutdown HTTP/1.1\r\n"));
        assert!(request.contains("X-Scriber-Token: shutdown-secret\r\n"));
    }

    #[test]
    fn shell_ipc_env_pairs_are_added_only_when_configured() {
        assert!(shell_ipc_env_pairs(None).is_empty());

        let config = shell_ipc::ShellIpcConfig {
            pipe_name: r"\\.\pipe\scriber-shell-test".to_string(),
            token: "secret-token".to_string(),
        };
        let pairs = shell_ipc_env_pairs(Some(&config));

        assert_eq!(pairs.len(), 3);
        assert!(pairs.contains(&(SHELL_IPC_PIPE_ENV, config.pipe_name.clone())));
        assert!(pairs.contains(&(SHELL_IPC_TOKEN_ENV, config.token.clone())));
        assert!(pairs.contains(&(SHELL_IPC_API_VERSION_ENV, "1".to_string())));
    }

    #[test]
    fn shell_menu_item_filter_accepts_only_owned_items() {
        assert!(is_shell_menu_item(MENU_ITEM_SHOW_WINDOW));
        assert!(is_shell_menu_item(MENU_ITEM_RESTART_BACKEND));
        assert!(is_shell_menu_item(MENU_ITEM_REFRESH_RECENT));
        assert!(is_shell_menu_item(MENU_ITEM_QUIT));
        assert!(is_shell_menu_item(&format!(
            "{MENU_ITEM_COPY_TRANSCRIPT_PREFIX}mic-00001"
        )));
        assert!(!is_shell_menu_item("copy"));
    }

    #[test]
    fn recent_transcript_ids_filter_invalid_ids_status_and_limit() {
        let mut items = vec![
            serde_json::json!({
                "id": "mic-failed",
                "status": "failed",
                "title": "Failed transcript",
                "date": "Today",
                "type": "mic"
            }),
            serde_json::json!({
                "id": "../secret",
                "status": "completed",
                "title": "Path traversal",
                "date": "Today",
                "type": "mic"
            }),
            serde_json::json!({
                "id": "bad?id=1",
                "status": "completed",
                "title": "Query id",
                "date": "Today",
                "type": "mic"
            }),
        ];
        for index in 0..(TRAY_RECENT_TRANSCRIPT_LIMIT + 2) {
            items.push(serde_json::json!({
                "id": format!("mic-{index:05}"),
                "status": "completed",
                "title": format!("Transcript {index}"),
                "date": "Today",
                "type": "mic"
            }));
        }
        let value = serde_json::json!({ "items": items });

        let ids = recent_transcript_ids_from_value(&value).expect("transcript ids");

        assert_eq!(ids.len(), TRAY_RECENT_TRANSCRIPT_LIMIT);
        assert!(ids.iter().all(|id| is_safe_transcript_id(id)));
        assert_eq!(ids[0], "mic-00000");
        assert_eq!(ids.last().map(String::as_str), Some("mic-00004"));
        assert!(!ids.iter().any(|id| id == "mic-failed"));
    }

    #[test]
    fn recent_transcript_ids_reject_missing_items_array() {
        let err = recent_transcript_ids_from_value(&serde_json::json!({"items": null}))
            .expect_err("missing items must be rejected");

        assert_eq!(err, "backend transcript list did not include items");
    }

    #[test]
    fn transcript_ids_allow_only_safe_path_characters() {
        assert!(is_safe_transcript_id("mic-00001"));
        assert!(is_safe_transcript_id(
            "550e8400-e29b-41d4-a716-446655440000"
        ));
        assert!(!is_safe_transcript_id(""));
        assert!(!is_safe_transcript_id("../secret"));
        assert!(!is_safe_transcript_id("bad?id=1"));
        assert!(!is_safe_transcript_id(&"x".repeat(161)));
    }

    #[test]
    fn tray_copy_requires_the_selected_id_and_completed_nonempty_content() {
        let mut value =
            serde_json::json!({"id": "mic-1", "status": "completed", "content": "  final\ntext  "});
        assert_eq!(
            super::validated_tray_copy_content(&value, "mic-1"),
            Ok("  final\ntext  ")
        );
        assert_eq!(
            super::validated_tray_copy_content(&value, "mic-2"),
            Err("transcript_unavailable")
        );
        for status in ["recording", "processing", "failed", "stopped"] {
            value["status"] = serde_json::json!(status);
            assert_eq!(
                super::validated_tray_copy_content(&value, "mic-1"),
                Err("transcript_not_completed")
            );
        }
        value["status"] = serde_json::json!("completed");
        value["content"] = serde_json::json!("before\0after");
        assert_eq!(
            super::validated_tray_copy_content(&value, "mic-1"),
            Err("transcript_unsupported_text")
        );
        value["content"] = serde_json::json!(" \r\n ");
        assert_eq!(
            super::validated_tray_copy_content(&value, "mic-1"),
            Err("transcript_empty")
        );
        assert_eq!(
            super::validated_tray_copy_content(&serde_json::json!({}), "mic-1"),
            Err("transcript_unavailable")
        );
    }

    #[test]
    fn clipboard_open_retries_transient_contention_with_a_strict_wait_limit() {
        for (unavailable_attempts, expected_success, expected_attempts) in
            [(0, true, 1), (3, true, 4), (usize::MAX, false, 10)]
        {
            let mut attempts = 0;
            let mut waits = Vec::new();
            let opened = super::retry_clipboard_open(
                || {
                    attempts += 1;
                    attempts > unavailable_attempts
                },
                |delay| waits.push(delay),
            );
            assert_eq!(opened, expected_success);
            assert_eq!(attempts, expected_attempts);
            assert_eq!(
                waits,
                vec![Duration::from_millis(20); expected_attempts - 1]
            );
        }
    }

    #[cfg(windows)]
    #[test]
    fn tray_clipboard_rejects_a_missing_owner_without_touching_the_clipboard() {
        assert_eq!(
            super::copy_text_to_clipboard_with_owner(std::ptr::null_mut(), "fixture"),
            Err("clipboard owner window unavailable".to_string())
        );
    }

    #[test]
    fn tray_click_opens_custom_panel() {
        assert!(should_show_window_for_tray_click(
            MouseButton::Left,
            Some(MouseButtonState::Up)
        ));
        assert!(should_show_window_for_tray_click(MouseButton::Left, None));
        assert!(!should_show_window_for_tray_click(
            MouseButton::Left,
            Some(MouseButtonState::Down)
        ));
        assert!(should_show_window_for_tray_click(
            MouseButton::Right,
            Some(MouseButtonState::Up)
        ));
    }

    #[test]
    fn desktop_taskbar_icon_uses_the_high_resolution_contrast_safe_identity() {
        let desktop_icon = desktop_window_icon_image();
        let tray_icon = tray_icon_image(TrayIconKind::Normal, 1.0);

        assert_eq!(desktop_icon.width(), 256);
        assert_eq!(desktop_icon.height(), 256);
        assert_eq!(desktop_icon.rgba().len(), 256 * 256 * 4);
        assert_eq!(tray_icon.width(), 16);
        assert_eq!(tray_icon.height(), 16);
    }

    #[test]
    fn tray_icon_uses_a_native_raster_for_common_windows_scale_factors() {
        for (scale_factor, expected_size) in [
            (1.0, 16),
            (1.25, 20),
            (1.5, 24),
            (1.75, 28),
            (2.0, 32),
            (2.25, 36),
            (2.5, 40),
            (3.0, 48),
        ] {
            assert_eq!(tray_icon_size_for_scale_factor(scale_factor), expected_size);
            let icon = tray_icon_image(TrayIconKind::Normal, scale_factor);
            assert_eq!(icon.width(), expected_size);
            assert_eq!(icon.height(), expected_size);
            assert_eq!(
                icon.rgba().len(),
                (expected_size * expected_size * 4) as usize
            );
        }
    }

    #[cfg(windows)]
    #[test]
    fn bundled_ico_builds_process_lifetime_big_and_small_win32_icons() {
        let ico = include_bytes!("../icons/icon.ico");
        let big_bits =
            ico_resource_bits_for_size(ico, WINDOWS_TASKBAR_ICON_SIZE).expect("256px frame");
        let small_bits =
            ico_resource_bits_for_size(ico, WINDOWS_TITLEBAR_ICON_SIZE).expect("32px frame");

        assert!(big_bits.starts_with(b"\x89PNG\r\n\x1a\n"));
        assert!(small_bits.starts_with(b"\x89PNG\r\n\x1a\n"));

        let native = native_windows_window_icons().expect("native Windows icons");
        assert!(!native.big.raw().is_null());
        assert!(!native.small.raw().is_null());
        assert_ne!(native.big.raw(), native.small.raw());
    }

    #[cfg(windows)]
    #[test]
    fn ico_frame_parser_rejects_out_of_bounds_resource_data() {
        let mut ico = vec![0_u8; 22];
        ico[2] = 1; // ICO resource type.
        ico[4] = 1; // One directory entry.
        ico[6] = 32;
        ico[7] = 32;
        ico[14..18].copy_from_slice(&8_u32.to_le_bytes());
        ico[18..22].copy_from_slice(&22_u32.to_le_bytes());

        let error = ico_resource_bits_for_size(&ico, 32).expect_err("invalid resource range");
        assert!(error.contains("outside the ICO resource"));
    }

    #[test]
    fn tray_icon_state_prioritizes_recording_then_update_then_normal() {
        let normal = TrayStatus::from(&TrayStatusInner::default());
        assert_eq!(tray_icon_kind(&normal), TrayIconKind::Normal);

        let update = TrayStatus::from(&TrayStatusInner {
            update_available: true,
            ..TrayStatusInner::default()
        });
        assert_eq!(tray_icon_kind(&update), TrayIconKind::Update);

        let installing = TrayStatus::from(&TrayStatusInner {
            update_installing: true,
            ..TrayStatusInner::default()
        });
        assert_eq!(tray_icon_kind(&installing), TrayIconKind::Update);

        let recording_during_update = TrayStatus::from(&TrayStatusInner {
            recording_active: true,
            update_available: true,
            update_installing: true,
            ..TrayStatusInner::default()
        });
        assert_eq!(
            tray_icon_kind(&recording_during_update),
            TrayIconKind::Recording
        );
    }

    #[test]
    fn tray_status_skips_unchanged_updates_but_preserves_each_public_transition() {
        let state = TrayState::default();
        for _ in 0..100 {
            let (status, changed) = state.update(|inner| inner.recording_active = false);
            assert!(!changed);
            assert!(!status.recording_active);
        }
        assert!(state.update(|inner| inner.recording_active = true).1);
        assert!(!state.update(|inner| inner.recording_active = true).1);
        assert!(
            state
                .update(|inner| inner.recording_mode = "meeting".into())
                .1
        );
        assert!(state.update(|inner| inner.update_available = true).1);
        assert!(state.update(|inner| inner.update_installing = true).1);
        assert!(
            state
                .update(|inner| inner.update_version = Some("1.2.3".into()))
                .1
        );
        assert!(
            state
                .update(|inner| inner.update_message = "Installing".into())
                .1
        );
        let (status, changed) = state.update(|_| {});
        assert!(!changed);
        assert!(status.recording_active && status.update_available && status.update_installing);
        assert_eq!(status.recording_mode, "meeting");
        assert_eq!(status.update_version.as_deref(), Some("1.2.3"));
        assert_eq!(status.update_message, "Installing");
    }

    #[test]
    fn tray_panel_fits_the_scaled_monitor_work_area() {
        for scale in [1.0, 1.25, 1.5, 2.0] {
            let width = 1920.0 / scale;
            let height = 1040.0 / scale;
            let (panel_width, panel_height) = super::tray_panel_size_for_work_area(width, height);
            let (x, y) = super::tray_panel_position_for_work_area(
                -width,
                0.0,
                width,
                height,
                panel_width,
                panel_height,
                super::TRAY_PANEL_MARGIN,
            );
            assert!(x >= -width);
            assert!(y >= 0.0);
            assert!(x + panel_width <= 0.0);
            assert!(y + panel_height <= height);
            assert!(panel_width <= super::TRAY_PANEL_WIDTH);
            assert!(panel_height <= super::TRAY_PANEL_HEIGHT);
        }
        assert_eq!(super::tray_panel_size_for_work_area(0.0, 0.0), (1.0, 1.0));
    }

    #[test]
    fn tray_tooltip_uses_the_selected_interface_locale() {
        let recording = TrayStatus::from(&TrayStatusInner {
            recording_active: true,
            ..TrayStatusInner::default()
        });
        assert_eq!(tray_tooltip(&recording, UiLocale::De), "Scriber nimmt auf");
        assert_eq!(
            tray_tooltip(&recording, UiLocale::En),
            "Scriber is recording"
        );

        let update = TrayStatus::from(&TrayStatusInner {
            update_available: true,
            update_version: Some("0.5.33".to_string()),
            ..TrayStatusInner::default()
        });
        assert_eq!(
            tray_tooltip(&update, UiLocale::De),
            "Scriber 0.5.33 kann installiert werden"
        );
        assert_eq!(
            tray_tooltip(&update, UiLocale::En),
            "Scriber 0.5.33 is ready to install"
        );
    }

    #[test]
    fn only_main_window_close_is_routed_to_the_tray() {
        assert!(should_hide_window_instead_of_closing("main"));
        assert!(!should_hide_window_instead_of_closing("tray-panel"));
        assert!(!should_hide_window_instead_of_closing("recording-overlay"));
    }

    fn unique_test_dir(label: &str) -> PathBuf {
        std::env::temp_dir().join(format!("scriber-{label}-{}", unique_test_id()))
    }

    fn unique_test_id() -> String {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        format!("{}-{nanos}", std::process::id())
    }
}
