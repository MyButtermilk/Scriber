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

#[derive(Default)]
struct NativeDeviceObserveOnlyLogState {
    observed_count: u64,
    last_logged_at: Option<Instant>,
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
                match event {
                    tauri::WindowEvent::CloseRequested { .. } => {
                        // Destroy the main WebView2 when closed to the tray so tray-idle
                        // holds zero Chromium renderer/GPU processes. `RunEvent::ExitRequested`
                        // keeps the shell process alive until explicit Quit, and `show_main_window`
                        // recreates the WebView lazily on demand.
                        write_shell_log(
                            "main window close requested; destroying WebView2 to tray (lazy recreate on show)",
                        );
                    }
                    tauri::WindowEvent::Destroyed => {
                        // Release any stranded update-install gate owned by the closed WebView
                        // so a later install attempt is never permanently blocked.
                        desktop_update::release_on_window_destroyed(window.app_handle());
                    }
                    _ => {}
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
        tauri::RunEvent::ExitRequested { code, api, .. } => {
            if code.is_none() && !EXPLICIT_SHELL_EXIT_REQUESTED.load(Ordering::SeqCst) {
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

const UPDATES_SETTINGS_PATH: &str = "/settings#settings-updates";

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
                let _ = show_main_window_path(&app, UPDATES_SETTINGS_PATH);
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
    if let Some(command) = TrayMicCommand::from_action(action) {
        return command.send(app);
    }
    match action.trim() {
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
        "check_updates" => {
            check_for_updates_from_tray(app);
            Ok(())
        }
        "install_update" => {
            show_main_window_path(app, UPDATES_SETTINGS_PATH)?;
            let _ = app.emit(TRAY_STATUS_EVENT, tray_status_for_app(app));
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
}
