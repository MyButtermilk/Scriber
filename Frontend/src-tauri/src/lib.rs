mod audio_codec;
mod audio_devices;
#[allow(dead_code)] // The shell needs only the header constants; the audio worker uses the rest.
mod audio_frame_pipe;
mod audio_sidecar_client;
mod desktop_update;
mod diagnostic_logging;
mod dictation_target;
mod export_dialog;
mod file_import;
mod native_overlay;
mod outlook_config;
mod redaction;
#[cfg(windows)]
mod remote_hotkey;
mod shell_ipc;
mod shutdown_endpoint;
mod win32_overlay;
mod win32_overlay_lanes;
mod win32_overlay_render;
#[cfg(all(not(test), windows))]
mod win32_text;
mod win32_tray_panel;
mod win32_tray_panel_render;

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
/// Ceiling for the doubled limit: long enough for the update work of a huge
/// library on a starved PC, short enough to still replace a hung process.
const BACKEND_START_TIMEOUT_MAX: Duration = Duration::from_secs(480);
/// Longest pause between failed backend starts or hotkey registrations.
const SUPERVISOR_RETRY_MAX: Duration = Duration::from_secs(30);
const BACKEND_START_TIMEOUT_ENV: &str = "SCRIBER_BACKEND_START_TIMEOUT_MS";
const BACKEND_UNHEALTHY_TIMEOUT: Duration = Duration::from_secs(30);
const BACKEND_UNHEALTHY_TIMEOUT_ENV: &str = "SCRIBER_BACKEND_UNHEALTHY_TIMEOUT_MS";
const BACKEND_SUPERVISOR_IDLE_INTERVAL: Duration = Duration::from_secs(45);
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

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq)]
struct HotkeyCaptureOwner {
    renderer: u64,
    capture: u64,
}

struct DesktopHotkeyStateInner {
    registered_hotkey: Option<String>,
    remote_degraded: bool,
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
    capture_requested: bool,
    capture_owner: HotkeyCaptureOwner,
    capture_generation: u64,
    push_to_talk_gesture: Option<(u32, String)>,
    push_to_talk_revision: u64,
}

impl DesktopHotkeyStateInner {
    fn clear_bindings(&mut self) {
        self.registered_hotkey = None;
        self.registered_hotkey_id = None;
        self.post_processing_hotkey = None;
        self.post_processing_hotkey_id = None;
        self.post_processing_enabled = false;
        self.meeting_hotkey = None;
        self.meeting_hotkey_id = None;
        self.last_dispatched_at = None;
        // A release still owns its UUID until action_for_event consumes it.
    }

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

#[derive(Default)]
struct NativeDeviceObserveOnlyLogState {
    observed_count: u64,
    last_logged_at: Option<Instant>,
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
    audio_sidecar_client::warm_standby_audio_sidecar_async();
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
    // Python asks for the monitor state through shell IPC and can be ready before
    // the first window exists, so register the monitor before starting Python.
    let native_device_events =
        NativeDeviceEventsState::new(start_native_device_event_monitor(&backend_manager));
    // Bind the launch inputs before any WebView exists, then start Python on its
    // own thread. Building the desktop takes about a second after a cold boot,
    // and the backend does not depend on it. The supervisor takes over in setup;
    // the state lock keeps the two from starting a second process.
    match backend_manager.configure_launch(
        context.package_info().version.to_string(),
        tauri::utils::platform::resource_dir(context.package_info(), &tauri::Env::default()).ok(),
    ) {
        Ok(()) => {
            let early_manager = backend_manager.clone();
            std::thread::spawn(move || {
                let status = early_manager.ensure_started();
                write_shell_log(&format!(
                    "early backend ensure finished before desktop setup running={}",
                    status.running
                ));
            });
        }
        Err(err) => write_shell_log(&format!("early backend launch unavailable: {err}")),
    }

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
        .on_page_load(|view, payload| {
            // A reload replaces the document without destroying its native window.
            if matches!(payload.event(), tauri::webview::PageLoadEvent::Started) {
                desktop_update::release_window(view.app_handle(), view.label());
                if view.label() == MAIN_WINDOW_LABEL {
                    file_import::discard_document(view.app_handle());
                    release_hotkey_capture_of_destroyed_window(view.app_handle(), view.label());
                }
            }
        })
        .on_window_event(|window, event| {
            if window.label() == native_overlay::OVERLAY_WINDOW_LABEL {
                native_overlay::record_window_event(event);
            }
            if matches!(event, tauri::WindowEvent::Destroyed) {
                desktop_update::release_window(window.app_handle(), window.label());
                release_hotkey_capture_of_destroyed_window(window.app_handle(), window.label());
            }
            if should_hide_window_instead_of_closing(window.label()) {
                file_import::main_window_event(window, event);
            }
        })
        .manage(single_instance_guard)
        .manage(BenchmarkHotkeyState::from_env())
        .manage(DesktopHotkeyState::new())
        .manage(PendingNavigationState::default())
        .manage(file_import::FileImportState::default())
        .manage(TrayState::default())
        .manage(UiLocaleState::default())
        .manage(native_device_events)
        .manage(ShellIpcState::new(shell_ipc_config, shell_ipc_handle))
        .manage(export_dialog::MeetingExportRegistry::default())
        .manage(backend_manager)
        .setup(move |app| {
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
            // Shell state is ready. Watch the backend on the supervisor thread
            // while the hidden overlay and autostart finish.
            start_backend_supervisor(app.handle().clone());
            match native_overlay::create_overlay_window(app) {
                Ok(()) => write_shell_log("native overlay hidden window precreated"),
                Err(err) => write_shell_log(&format!(
                    "native overlay hidden window precreate skipped: {err}"
                )),
            }
            apply_desktop_autostart_preference(app.handle());
            write_shell_log(
                "setup backend supervision and global hotkey registration deferred to supervisor",
            );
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
            ensure_backend_running,
            restart_backend,
            get_desktop_autostart,
            set_desktop_autostart,
            global_hotkey_status,
            navigation_listener_ready,
            acknowledge_navigation,
            refresh_global_hotkey,
            hotkey_capture_renderer,
            set_global_hotkey_capture_active,
            file_import::file_import_document,
            file_import::set_file_import_active,
            initialize_desktop_window_frame,
            set_ui_locale,
            tray_status,
            set_tray_update_status,
            desktop_update::install_desktop_update,
            desktop_update::confirm_desktop_update_install,
            set_tray_recording_state,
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

    app.run(|app, event| match event {
        tauri::RunEvent::ExitRequested { code, api, .. } => {
            if code.is_none() {
                // Closing the last WebView is a tray action. Explicit exits
                // (including request_restart) supply an exit code.
                api.prevent_exit();
                return;
            }
            shutdown_shell(app);
            #[cfg(windows)]
            if code == Some(tauri::RESTART_EXIT_CODE) {
                app.state::<SingleInstanceGuard>().announce_restart();
            }
        }
        tauri::RunEvent::Exit => shutdown_shell(app),
        _ => {}
    });
}

fn shutdown_shell<R: Runtime>(app: &AppHandle<R>) {
    app.state::<DesktopHotkeyState>().stop_remote();
    app.state::<BackendManager>()
        .shutdown(BackendShutdown::Exit);
}

fn request_shell_exit<R: Runtime>(app: &AppHandle<R>, restart: bool) {
    if EXPLICIT_SHELL_EXIT_REQUESTED.swap(true, Ordering::SeqCst) {
        return;
    }
    // Keep the dispatcher available for shell IPC while Python drains work.
    // The RunEvent fallback shares the same shutdown and absolute deadline.
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        shutdown_shell(&app);
        if restart {
            // request_restart can fall back to an immediate process restart
            // without delivering RunEvent::ExitRequested.
            #[cfg(windows)]
            app.state::<SingleInstanceGuard>().announce_restart();
            app.request_restart();
        } else {
            app.exit(0);
        }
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
    #[cfg(all(not(test), windows))]
    {
        let action_app = app.handle().clone();
        let recent_app = app.handle().clone();
        if let Err(err) = win32_tray_panel::set_callbacks(
            move |action| {
                // A native click is not an install capability for tray_action IPC.
                if action == "install_update" {
                    desktop_update::install_from_tray(&action_app);
                    return Ok(());
                }
                let res = handle_tray_action(&action_app, &action);
                if let Err(err) = &res {
                    let action_kind = action.split(':').next().unwrap_or("unknown");
                    write_shell_log(&format!(
                        "native tray panel action {action_kind} failed: {err}"
                    ));
                }
                res
            },
            move || {
                refresh_tray_recent_cache_for_app(&recent_app);
            },
        ) {
            write_shell_log(&format!("native tray panel init warning: {err}"));
        }
    }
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

    if let Some(page) = TRAY_PAGES.iter().find(|page| page.menu_id == item_id) {
        let app = app.clone();
        tauri::async_runtime::spawn_blocking(move || {
            let _ = show_main_window_path(&app, page.path);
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
        MENU_ITEM_START_LIVE | MENU_ITEM_STOP_LIVE => {
            let command = if item_id == MENU_ITEM_STOP_LIVE {
                TrayMicCommand::Stop
            } else {
                TrayMicCommand::Start
            };
            // Menu events run on the main UI thread; the supervisor check and
            // backend HTTP must not block it.
            let app = app.clone();
            tauri::async_runtime::spawn_blocking(move || {
                if let Err(err) = command.send(&app) {
                    write_shell_log(&format!("live recording tray action failed: {err}"));
                }
            });
        }
        MENU_ITEM_INSTALL_UPDATE => desktop_update::install_from_tray(app),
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
        MENU_ITEM_QUIT => request_shell_exit(app, false),
        _ => {}
    }
}

fn emit_tray_status_for_app<R: Runtime>(app: &AppHandle<R>, status: &TrayStatus) {
    let _ = app.emit(TRAY_STATUS_EVENT, status.clone());
    #[cfg(all(not(test), windows))]
    win32_tray_panel::update_model(build_tray_panel_model(app));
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

#[cfg(all(not(test), windows))]
fn show_tray_panel_for_app<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    win32_tray_panel::toggle(build_tray_panel_model(app))
}

#[cfg(any(test, not(windows)))]
fn show_tray_panel_for_app<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    show_main_window(app);
    Ok(())
}

fn hide_tray_panel_for_app<R: Runtime>(app: &AppHandle<R>) -> Result<(), String> {
    #[cfg(all(not(test), windows))]
    win32_tray_panel::hide();
    if let Some(window) = app.get_webview_window(TRAY_PANEL_LABEL) {
        window
            .close()
            .map_err(|err| format!("tray panel close failed: {err}"))?;
    }
    Ok(())
}

fn show_main_window_path<R: Runtime>(app: &AppHandle<R>, path: &str) -> Result<(), String> {
    show_main_window(app);
    let navigation = app.state::<PendingNavigationState>().queue(path);
    app.emit_to(MAIN_WINDOW_LABEL, TRAY_NAVIGATE_EVENT, navigation)
        .map_err(|err| format!("main window navigation event failed: {err}"))
}

fn handle_tray_action<R: Runtime>(app: &AppHandle<R>, action: &str) -> Result<(), String> {
    let action = action.trim();
    if let Some(command) = TrayMicCommand::from_action(action) {
        return command.send(app);
    }
    if let Some(page) = TRAY_PAGES.iter().find(|page| page.action == action) {
        show_main_window_path(app, page.path)?;
        return hide_tray_panel_for_app(app);
    }
    match action {
        "check_updates" => {
            desktop_update::check_from_tray(app);
            Ok(())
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
            write_shell_log("application restart requested from tray panel");
            request_shell_exit(app, true);
            Ok(())
        }
        "quit" => {
            request_shell_exit(app, false);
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

fn should_show_tray_panel_for_click(
    button: MouseButton,
    button_state: Option<MouseButtonState>,
) -> bool {
    matches!(button, MouseButton::Left | MouseButton::Right)
        && button_state
            .map(|state| state == MouseButtonState::Up)
            .unwrap_or(true)
}

fn status_from_state(state: &BackendState, ready: bool) -> BackendStatus {
    // While a managed child is detached for termination the shell still owns
    // that lifecycle: report it as a managed backend that is (re)starting, so
    // callers wait instead of treating the port as free or external.
    let terminating = state.terminating.is_some();
    let ready = ready && !terminating && state.control.shutdown_reason().is_none();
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

fn drain_after_unexpected_exit(mut termination: ManagedBackendTermination) {
    if let Some((launch_kind, outcome)) = termination.unexpected.take() {
        let Some(mut child) = termination.child.take() else {
            return;
        };
        let pid = child.id();
        let pid_hash = diagnostic_process_id_hash(pid);
        match outcome {
            Ok(status) => {
                write_backend_exit_metadata(pid, &launch_kind, &status.to_string());
                let stopped = audio_sidecar_client::shutdown_all_audio_sidecars(
                    "managedBackendExitedUnexpectedly",
                );
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) after unexpected backend exit pid_hash={pid_hash}"
                ));
            }
            Err(err) => {
                write_backend_exit_metadata(pid, &launch_kind, &format!("inspect failed: {err}"));
                let stopped = audio_sidecar_client::shutdown_all_audio_sidecars(
                    "managedBackendInspectionFailed",
                );
                write_shell_log(&format!(
                    "stopped {stopped} audio sidecar(s) after backend inspection failure pid_hash={pid_hash}"
                ));
                // The handle is ours but we could not verify its liveness.
                // Do not probe a potentially reused port with the token.
                let _ = child.kill();
                let _ = wait_for_child_exit(&mut child, BACKEND_TERMINATE_TIMEOUT);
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
    let generation = state.advance_session();
    state.terminating = Some(generation);
    state.message = message.to_string();
    let termination = ManagedBackendTermination {
        unexpected: None,
        python_redirector: state.launch_kind == "python-module",
        shutdown: state.control.shutdown_reason(),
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
    if termination.unexpected.is_some() {
        return drain_after_unexpected_exit(termination);
    }
    terminate_managed_child_with_audio(
        termination,
        audio_sidecar_client::shutdown_all_audio_sidecars,
    );
}

fn terminate_managed_child_with_audio(
    termination: ManagedBackendTermination,
    drain_audio: impl Fn(&str) -> usize,
) {
    let stopped = drain_audio(match termination.shutdown {
        Some(BackendShutdown::Exit) => "shellExit",
        Some(BackendShutdown::Update(_)) => "desktopUpdateInstall",
        None => "managedBackendReplacement",
    });
    if stopped > 0 {
        write_shell_log(&format!(
            "stopped {stopped} audio sidecar(s) before managed backend replacement"
        ));
    }
    let ManagedBackendTermination {
        child,
        mut job,
        access,
        python_redirector,
        ..
    } = termination;
    if let Some(mut child) = child {
        let pid = child.id();
        let pid_hash = diagnostic_process_id_hash(pid);
        let redirector_job = job.as_ref().filter(|_| python_redirector);
        let request = if matches!(termination.shutdown, Some(BackendShutdown::Update(_))) {
            // The conditional update request already woke run_server. Its
            // listener can be closed while persistence is still draining.
            // Give it the normal grace interval without a second POST.
            if let Ok((_, port)) = parse_loopback_backend_url(&access.base_url) {
                clear_pooled_backend_streams(port);
            }
            Ok(ShutdownAck::Confirmed)
        } else {
            request_backend_shutdown(
                &access,
                || matches!(child.try_wait(), Ok(None)),
                |stream| shutdown_endpoint::owned_by_backend(stream, pid, redirector_job),
            )
        };
        let graceful_requested = match request {
            Ok(ShutdownAck::Confirmed) => {
                write_shell_log(&format!(
                    "graceful managed backend shutdown requested pid_hash={pid_hash}"
                ));
                true
            }
            Ok(ShutdownAck::Unconfirmed) => {
                write_shell_log("backend shutdown sent without confirmation; allowing cleanup");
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
        } else if !matches!(child.try_wait(), Ok(Some(_))) {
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
    let stopped = drain_audio("managedBackendReplacementFinal");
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

#[cfg(windows)]
fn format_registry_error(operation: &str, status: u32) -> String {
    format!(
        "Could not {operation}: {}",
        std::io::Error::from_raw_os_error(status as i32)
    )
}

fn unregister_global_shortcuts<R: Runtime>(
    app: &AppHandle<R>,
    hotkeys: &DesktopHotkeyState,
) -> Result<(), String> {
    let ui_app = app.clone();
    unregister_shortcuts(
        hotkeys,
        |id| handle_shortcut_id_event(app, id, ShortcutState::Released, || None),
        |task| app.run_on_main_thread(task).map_err(|err| err.to_string()),
        move || {
            ui_app
                .global_shortcut()
                .unregister_all()
                .map_err(|err| err.to_string())
        },
        Duration::from_secs(3),
    )
}

/// The caller owns the registration lock until the UI operation completes.
fn unregister_shortcuts(
    hotkeys: &DesktopHotkeyState,
    release: impl FnOnce(u32),
    dispatch: impl FnOnce(Box<dyn FnOnce() + Send>) -> Result<(), String>,
    unregister: impl FnOnce() -> Result<(), String> + Send + 'static,
    queue_timeout: Duration,
) -> Result<(), String> {
    use std::sync::mpsc::{sync_channel, RecvTimeoutError};

    // The plugin filters releases against its current map. Close admission
    // before tearing it down, then finish the held gesture through the usual
    // release path. A racing physical or RDP release consumes the same UUID
    // at most once. Neither dispatch nor joining the RDP thread may own inner.
    let held = {
        let mut state = lock_unpoisoned(&hotkeys.inner);
        state.clear_bindings();
        state.push_to_talk_gesture.as_ref().map(|(id, _)| *id)
    };
    if let Some(id) = held {
        release(id);
    }
    hotkeys.stop_remote();

    // global-shortcut 2.4.1 holds its map while waiting for the UI thread.
    // WM_HOTKEY also locks that map on the UI thread. Run the entire plugin
    // call there so Wry executes its nested UI operation inline.
    let (tx, rx) = sync_channel(1);
    let queued = Arc::new(AtomicBool::new(true));
    let pending = Arc::clone(&queued);
    dispatch(Box::new(move || {
        if pending.swap(false, Ordering::AcqRel) {
            let _ = tx.send(unregister());
        }
    }))?;
    match rx.recv_timeout(queue_timeout) {
        Ok(result) => result,
        Err(RecvTimeoutError::Timeout) if queued.swap(false, Ordering::AcqRel) => {
            Err("Global shortcut removal timed out in the UI queue".into())
        }
        // Once started, wait for the OS result. An abandoned operation must
        // never clear a newer registration after the worker releases its lock.
        Err(_) => rx
            .recv()
            .map_err(|_| "Global shortcut removal was cancelled".to_string())?,
    }
}

fn refresh_global_hotkey_for_app<R: Runtime>(
    app: &AppHandle<R>,
) -> Result<DesktopHotkeyStatus, String> {
    let hotkey_state = app.state::<DesktopHotkeyState>();
    let _registration_guard = lock_unpoisoned(&hotkey_state.registration);
    app.state::<BackendManager>().end_hotkey_pause();
    refresh_global_hotkey_for_app_locked(app, &hotkey_state)
}

fn refresh_global_hotkey_for_app_locked<R: Runtime>(
    app: &AppHandle<R>,
    hotkey_state: &DesktopHotkeyState,
) -> Result<DesktopHotkeyStatus, String> {
    let manager = app.state::<BackendManager>();
    let session = {
        let state = lock_unpoisoned(&manager.state);
        if state.terminating.is_some() || manager.shutdown_reason().is_some() {
            return Err("Backend is stopping".into());
        }
        state.session()
    };
    let result = apply_global_hotkey_config(app, hotkey_state, &manager, session);
    if !manager.finish_hotkey_refresh(session, result.is_ok()) {
        return Err("Backend changed during global hotkey registration".into());
    }
    result
}

fn apply_global_hotkey_config<R: Runtime>(
    app: &AppHandle<R>,
    hotkey_state: &DesktopHotkeyState,
    manager: &BackendManager,
    session: BackendSession,
) -> Result<DesktopHotkeyStatus, String> {
    if !tauri_global_hotkey_enabled() {
        let cleared = unregister_global_shortcuts(app, hotkey_state);
        hotkey_state.set_unregistered(
            "toggle".to_string(),
            false,
            format!("Global hotkey disabled via {TAURI_GLOBAL_HOTKEY_ENV}"),
        );
        cleared?;
        return Ok(hotkey_state.status());
    }

    if hotkey_state.is_capture_suspended() {
        // Capture already unregistered the shortcuts under this same lock.
        return Ok(hotkey_state.status());
    }

    let status = manager.ensure_started();
    if !lock_unpoisoned(&manager.state).owns_session(session) {
        return Err("Backend changed while checking global hotkey readiness".into());
    }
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
    if !lock_unpoisoned(&manager.state).owns_session(session) {
        return Err("Backend changed while reading global hotkey settings".into());
    }
    if config.hotkey.is_empty() {
        let cleared = unregister_global_shortcuts(app, hotkey_state);
        hotkey_state.set_unregistered(config.mode, true, "No global hotkey configured".to_string());
        cleared?;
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

    // A malformed saved binding must not unregister working shortcuts.
    let primary = parse_global_shortcut(&config.hotkey)?;
    if let Err(err) = unregister_global_shortcuts(app, hotkey_state) {
        let message = format!("Could not clear previous global shortcuts: {err}");
        hotkey_state.set_unregistered(config.mode, true, message.clone());
        return Err(message);
    }
    if let Err(err) = app.global_shortcut().register(primary) {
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
            .register(parse_global_shortcut(hotkey)?)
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
    handle_shortcut_id_event(app, shortcut.id(), event_state, || {
        dictation_target::capture(None)
    });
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

struct DesktopHotkeyState {
    inner: Mutex<DesktopHotkeyStateInner>,
    registration: Mutex<()>,
    #[cfg(windows)]
    remote: Mutex<Option<(Vec<String>, remote_hotkey::Monitor)>>,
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

include!("lib_state_and_helpers.rs");
include!("lib_commands.rs");
include!("lib_windows_and_tray.rs");
include!("lib_supervisor_runtime.rs");
include!("lib_backend_http.rs");

#[cfg(test)]
mod tests {
    include!("tests/lib_test.rs");
    #[cfg(windows)]
    #[path = "restart_handoff_test.rs"]
    mod restart_handoff;
    #[path = "shell_lifecycle_test.rs"]
    mod shell_lifecycle;
    #[path = "shortcut_dispatch_test.rs"]
    mod shortcut_dispatch;
}
